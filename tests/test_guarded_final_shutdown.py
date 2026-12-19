"""Exercise first shutdown fencing and real event enqueue ordering with fake dependencies."""
from concurrent.futures import Future
from contextlib import suppress
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from test_guarded_initializer_capability import Initializer

from one_dragon.base.operation import context_event_bus
from one_dragon.base.operation.application.application_run_context import (
    ApplicationRunContextStateEventEnum as StateEvent,
)
from one_dragon.base.operation.context_event_bus import ContextEventBus
from one_dragon.base.operation.one_dragon_context import OneDragonContext
from one_dragon.base.operation.run_input_admission import RunInputRejected
from zzz_od.context.zzz_context import ZContext


class ShutdownBarrier(Exception):
    pass


@pytest.mark.parametrize('outer', [False, True])
@pytest.mark.parametrize('stage', ['window', 'after_initializer'])
def test_first_production_shutdown_step_revokes_pending_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outer: bool, stage: str) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    bus = ContextEventBus()
    bus.listen_event(StateEvent.START, lambda item: None)
    monkeypatch.setattr(context_event_bus, '_od_event_bus_executor',
                        SimpleNamespace(submit=lambda callback, item: fixture.events.append(item.event_id) or Future()))
    fixture.run.event_bus = bus
    prepared, release, shutting, finish = Event(), Event(), Event(), Event()
    if stage == 'window':
        monkeypatch.setattr(fixture.controller.game_win, 'init_win', lambda: (prepared.set(), release.wait(3)))
    else:
        original = fixture.controller.init_before_context_run
        def initialize() -> bool:
            result = original()
            prepared.set()
            assert release.wait(3)
            return result
        monkeypatch.setattr(fixture.controller, 'init_before_context_run', initialize)
    def barrier() -> None:
        shutting.set()
        assert finish.wait(3)
        raise ShutdownBarrier()
    context = SimpleNamespace(_controller_lock=Lock(), _controller=fixture.controller,
                              controller=fixture.controller, run_context=fixture.run,
                              telemetry=SimpleNamespace(shutdown=barrier), _stop_btn_listener=barrier)
    context._begin_controller_shutdown = lambda: OneDragonContext._begin_controller_shutdown(context)
    fixture.run.ctx = context
    results = []
    runner = Thread(target=lambda: results.append(fixture.start()))
    def shutdown() -> None:
        with suppress(ShutdownBarrier):
            (ZContext.after_app_shutdown if outer else OneDragonContext.after_app_shutdown)(context)
    closer = Thread(target=shutdown)
    runner.start()
    try:
        assert prepared.wait(2)
        before = list(fixture.calls)
        closer.start()
        assert shutting.wait(2)
        release.set()
        runner.join(3)
        assert results == [False] and fixture.calls == before and not fixture.events
        assert fixture.request.stopped.is_set() and fixture.run.is_context_stop
        assert fixture.run.register_guarded_start(fixture.request) is False
    finally:
        release.set()
        finish.set()
        runner.join(3)
        if closer.ident is not None:
            closer.join(3)
        fixture.finish()


@pytest.mark.parametrize('fails', [False, True])
@pytest.mark.parametrize('register_before', [False, True])
def test_exact_abort_notifies_queued_and_future_shutdown_observers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool, register_before: bool) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    fixture.controller.keyboard_controller = SimpleNamespace(reset=lambda: None)
    fixture.controller.screenshot_controller.cleanup = lambda: None
    fixture.cleanup_fails = fails
    entered, release = Event(), Event()
    monkeypatch.setattr(fixture.controller.game_win, 'init_win', lambda: (entered.set(), release.wait(3)))
    outcomes = []
    def observe(ok: bool) -> None:
        assert fixture.controller._mac_virtual_hid_lock.acquire(False)
        fixture.controller._mac_virtual_hid_lock.release()
        outcomes.append(ok)
    runner = Thread(target=fixture.start)
    runner.start()
    try:
        assert entered.wait(2)
        assert fixture.controller.cleanup_after_app_shutdown() is False
        if register_before:
            fixture.controller.on_shutdown_complete(observe)
        release.set()
        runner.join(3)
        if not register_before:
            fixture.controller.on_shutdown_complete(observe)
        fixture.controller.on_shutdown_complete(observe)
        assert outcomes == [not fails, not fails] and fixture.closed == [True]
        if fails:
            assert fixture.controller._mac_virtual_hid_mouse is fixture.helper
            with pytest.raises(RunInputRejected):
                fixture.controller._get_mac_virtual_hid_mouse()
        else:
            assert fixture.controller._shutdown_complete
    finally:
        release.set()
        runner.join(3)
        fixture.finish()


@pytest.mark.parametrize('start_wins', [False, True])
def test_real_bus_orders_start_and_stop_enqueue_without_running_listeners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_wins: bool) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    bus = ContextEventBus()
    fixture.run.event_bus = bus
    entered, release = Event(), Event()
    queue, delivered, owner_stops = [], [], []
    for event in (StateEvent.START, StateEvent.STOP, StateEvent.PAUSE):
        bus.listen_event(event, lambda item: delivered.append(item.event_id))
    def submit(callback: Any, item: Any) -> Future:
        if item.event_id == StateEvent.START:
            entered.set()
            assert release.wait(3)
        queue.append(item.event_id)
        return Future()
    monkeypatch.setattr(context_event_bus, '_od_event_bus_executor', SimpleNamespace(submit=submit))
    fixture.request.owner_stop = lambda: owner_stops.append(True)
    if not start_wins:
        monkeypatch.setattr(fixture.controller.game_win, 'init_win', lambda: (entered.set(), release.wait(3)))
    results = []
    runner = Thread(target=lambda: results.append(fixture.start()))
    runner.start()
    try:
        assert entered.wait(2)
        result = fixture.run.stop_running()
        assert fixture.request.stopped.is_set() and owner_stops == [True]
        assert queue == [] and delivered == []
        if start_wins:
            assert result.finish_reason.value == 'STOP_REQUESTED'
            assert fixture.run.is_context_running
        release.set()
        runner.join(3)
        relevant = [event for event in queue if event in (StateEvent.START, StateEvent.STOP)]
        assert relevant == ([StateEvent.START, StateEvent.STOP] if start_wins else [])
        assert results == [start_wins] and fixture.run.is_context_stop and not delivered
    finally:
        release.set()
        runner.join(3)
        fixture.finish()


def test_first_shutdown_without_registered_request_refuses_future_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    fixture.run.finish_guarded_start(fixture.request)
    context = SimpleNamespace(_controller_lock=Lock(), _controller=fixture.controller,
                              controller=fixture.controller, run_context=fixture.run)
    fixture.run.ctx = context
    try:
        OneDragonContext._begin_controller_shutdown(context)
        assert not fixture.run.register_guarded_start(fixture.request)
        assert not fixture.start() and not fixture.calls and not fixture.events and not fixture.closed
    finally:
        fixture.finish()


def test_first_shutdown_latches_before_a_constructor_mutex_is_released(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    context = SimpleNamespace(_controller_lock=Lock(), _controller=fixture.controller,
                              controller=fixture.controller, run_context=fixture.run)
    fixture.run.ctx = context
    stopped = Event()
    fixture.request.owner_stop = stopped.set
    fixture.controller._mac_virtual_hid_lock.acquire()
    closer = Thread(target=lambda: OneDragonContext._begin_controller_shutdown(context))
    closer.start()
    try:
        assert stopped.wait(2) and fixture.request.stopped.is_set()
    finally:
        fixture.controller._mac_virtual_hid_lock.release()
        closer.join(3)
        fixture.finish()


def test_first_shutdown_waits_for_already_winning_start_enqueue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    bus = ContextEventBus()
    fixture.run.event_bus = bus
    entered, release, cancelled, fenced = Event(), Event(), Event(), Event()
    queue = []
    for event in (StateEvent.START, StateEvent.PAUSE, StateEvent.STOP):
        bus.listen_event(event, lambda item: None)
    def submit(callback: Any, item: Any) -> Future:
        if item.event_id == StateEvent.START:
            entered.set()
            assert release.wait(3)
        queue.append(item.event_id)
        return Future()
    monkeypatch.setattr(context_event_bus, '_od_event_bus_executor', SimpleNamespace(submit=submit))
    fixture.request.owner_stop = cancelled.set
    context = SimpleNamespace(_controller_lock=Lock(), _controller=fixture.controller,
                              controller=fixture.controller, run_context=fixture.run)
    fixture.run.ctx = context
    results = []
    runner = Thread(target=lambda: results.append(fixture.start()))
    def shutdown() -> None:
        OneDragonContext._begin_controller_shutdown(context)
        fenced.set()
    closer = Thread(target=shutdown)
    runner.start()
    try:
        assert entered.wait(2)
        closer.start()
        assert cancelled.wait(2) and fixture.request.stopped.is_set()
        assert not fenced.is_set() and not queue
        release.set()
        runner.join(3)
        closer.join(3)
        assert fenced.is_set() and results == [True]
        fixture.run.stop_running()
        assert [event for event in queue if event in (StateEvent.START, StateEvent.STOP)] == [StateEvent.START, StateEvent.STOP]
    finally:
        release.set()
        runner.join(3)
        if closer.ident is not None:
            closer.join(3)
        fixture.finish()


def test_failed_replacement_claim_receives_terminal_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.config.game_account_config import GamePlatformEnum
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    fixture.cleanup_fails = True
    entered, release = Event(), Event()
    monkeypatch.setattr(fixture.controller.game_win, 'init_win', lambda: (entered.set(), release.wait(3)))
    context = SimpleNamespace(game_account_config=SimpleNamespace(platform=GamePlatformEnum.PC.value.value),
                              _controller_lock=Lock(), _controller=fixture.controller, _controller_shutting_down=False)
    context._controller_init_failed = lambda *args: ZContext._controller_init_failed(context, *args)
    context._resume_controller_init = lambda *args: ZContext._resume_controller_init(context, *args)
    runner = Thread(target=fixture.start)
    runner.start()
    try:
        assert entered.wait(2)
        ZContext.init_controller(context)
        assert context._controller_init_claim is not None
        release.set()
        runner.join(3)
        assert context._controller_init_claim is None
        assert context._controller_init_error == 'controller_cleanup_failed'
        assert context._controller is fixture.controller and fixture.closed == [True]
        assert fixture.controller._mac_virtual_hid_mouse is fixture.helper
    finally:
        release.set()
        runner.join(3)
        fixture.finish()
