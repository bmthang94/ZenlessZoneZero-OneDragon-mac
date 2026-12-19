"""Exercise release and full event teardown with fake input and isolated executors."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from test_guarded_initializer_capability import Initializer
from test_run_input_boundary import mouse_with_fake_pipe
from test_run_input_managed_launch import make_controller

from one_dragon.base.operation import context_event_bus
from one_dragon.base.operation.application import application_run_context
from one_dragon.base.operation.application.application_run_context import (
    ApplicationRunContextStateEventEnum as StateEvent,
)
from one_dragon.base.operation.context_event_bus import ContextEventBus
from one_dragon.base.operation.one_dragon_context import OneDragonContext
from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputRejected,
    bind_run_cleanup,
    bind_run_input,
)
from zzz_od.context.zzz_context import ZContext


@pytest.mark.parametrize('key', ['a', 'ctrl', 'mouse_left'])
@pytest.mark.parametrize('fault', ['none', 'missing', 'wrong', 'ack', 'timeout', 'wrong_token', 'detached'])
def test_exact_controller_release_after_first_fence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, fault: str) -> None:
    controller, writes = make_controller()
    controller.game_win = SimpleNamespace(is_win_active=True)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    controller.register_run_input(owner, token)
    assert owner.open_launch(token)
    with bind_run_input(owner, token):
        controller.btn_press(key)
    context = SimpleNamespace(_controller_lock=Lock(), _controller=controller, run_context=None)
    def telemetry_barrier() -> None:
        raise InterruptedError('Fixture telemetry barrier')
    context.telemetry = SimpleNamespace(shutdown=telemetry_barrier)
    context._begin_controller_shutdown = lambda: OneDragonContext._begin_controller_shutdown(context)
    with pytest.raises(InterruptedError):
        ZContext.after_app_shutdown(context)
    cleanup = owner.close(token)
    helper = controller._mac_virtual_hid_mouse
    if fault == 'detached':
        controller._managed_run_input = None
    elif fault == 'missing':
        controller._mac_virtual_hid_mouse = None
    elif fault == 'wrong':
        controller._mac_virtual_hid_mouse = mouse_with_fake_pipe()[0]
    elif fault == 'ack':
        helper._read_line = lambda timeout: 'CLOSED'
    active_cleanup = cleanup
    if fault == 'timeout':
        def missing_reply(timeout: float) -> str:
            raise TimeoutError('Fixture release reply exceeded its deadline')
        helper._read_line = missing_reply
    elif fault == 'wrong_token':
        foreign = RunInputAdmission()
        foreign_token = foreign.start()
        active_cleanup = foreign.close(foreign_token)
    try:
        with bind_run_cleanup(active_cleanup):
            if fault == 'none':
                controller.btn_release(key)
            else:
                with pytest.raises((RunInputRejected, RuntimeError, TimeoutError)):
                    controller.btn_release(key)
        if fault == 'none':
            evidence = owner.release_evidence(token, helper)
            assert evidence['acknowledged'] == 1
            assert len(writes) == 2
        else:
            assert owner.release_evidence(token, helper)['acknowledged'] == 0
        with bind_run_input(owner, token), pytest.raises((RunInputRejected, RuntimeError)):
            controller.btn_press(key)
    finally:
        active_cleanup.finish()
        cleanup.finish()


def patch_global_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )
    from one_dragon.base.conditional_operation.operator import ConditionalOperator
    from one_dragon.base.conditional_operation.state_record_service import (
        StateRecordService,
    )
    from one_dragon.base.operation.application_base import Application
    from one_dragon.base.operation.one_dragon_env_context import OneDragonEnvContext
    from one_dragon.utils import gpu_executor
    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
    for cls in (ConditionalOperator, OperationExecutor, StateRecordService, Application, OneDragonEnvContext, AutoBattleOperator):
        monkeypatch.setattr(cls, 'after_app_shutdown', lambda *args: None)
    monkeypatch.setattr(gpu_executor, 'shutdown', lambda **kwargs: None)


@pytest.mark.parametrize('outer', [False, True])
@pytest.mark.parametrize('enqueue_fails', ['none', 'pause', 'stop'])
def test_full_shutdown_settles_stop_before_shared_executor_closes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outer: bool, enqueue_fails: str) -> None:
    patch_global_cleanup(monkeypatch)
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    fixture.controller.keyboard_controller = SimpleNamespace(reset=lambda: None)
    fixture.controller.screenshot_controller.cleanup = lambda: None
    pool = ThreadPoolExecutor(max_workers=1)
    enqueuing, allow_start, unwinding, allow_unwind = Event(), Event(), Event(), Event()
    order, remaining = [], []
    def submit(callback: Any, item: Any) -> Any:
        if item.event_id == StateEvent.START:
            enqueuing.set()
            assert allow_start.wait(3)
        if ((enqueue_fails == 'stop' and item.event_id == StateEvent.STOP)
                or (enqueue_fails == 'pause' and item.event_id == StateEvent.PAUSE)):
            raise RuntimeError('Fixture enqueue unavailable')
        order.append(item.event_id)
        return pool.submit(callback, item)
    def close(**kwargs: Any) -> None:
        order.append('executor_closed')
        pool.shutdown(**kwargs)
    monkeypatch.setattr(context_event_bus, '_od_event_bus_executor', SimpleNamespace(submit=submit, shutdown=close))
    bus = ContextEventBus()
    for event in (StateEvent.START, StateEvent.PAUSE, StateEvent.STOP):
        bus.listen_event(event, lambda item: None)
    fixture.run.event_bus = bus
    stop_calls: list[bool] = []
    fixture.request.owner_stop = lambda: stop_calls.append(True)
    original = application_run_context.bind_pending_start_guard
    @contextmanager
    def resource_scope(check: Any) -> Any:
        with original(check) as resources:
            yield resources
            unwinding.set()
            assert allow_unwind.wait(3)
    monkeypatch.setattr(application_run_context, 'bind_pending_start_guard', resource_scope)
    context = SimpleNamespace(_controller_lock=Lock(), _controller=fixture.controller,
                              controller=fixture.controller, run_context=fixture.run,
                              telemetry=SimpleNamespace(shutdown=lambda: None),
                              withered_domain=SimpleNamespace(after_app_shutdown=lambda: None),
                              auto_battle_context=SimpleNamespace(after_app_shutdown=lambda: None),
                              _stop_btn_listener=lambda: None,
                              one_dragon_config=SimpleNamespace(clear_temp_instance_indices=lambda: None),
                              push_service=SimpleNamespace(after_app_shutdown=lambda: remaining.append('push')),
                              debug_trace_bus=SimpleNamespace(clear=lambda: remaining.append('debug')))
    context._begin_controller_shutdown = lambda: OneDragonContext._begin_controller_shutdown(context)
    fixture.run.ctx = context
    results = []
    runner = Thread(target=lambda: results.append(fixture.start()))
    runner.start()
    try:
        assert enqueuing.wait(2)
        assert fixture.run.stop_running().finish_reason.value == 'STOP_REQUESTED'
        competing = []
        stopper = Thread(target=lambda: competing.append(fixture.run.stop_running().finish_reason.value))
        stopper.start()
        stopper.join(2)
        assert not stopper.is_alive() and competing == ['STOP_REQUESTED'] and stop_calls == [True]
        allow_start.set()
        assert unwinding.wait(2)
        (ZContext.after_app_shutdown if outer else OneDragonContext.after_app_shutdown)(context)
        assert remaining == ['push', 'debug'] and fixture.run.is_context_stop
        if enqueue_fails != 'none':
            assert fixture.run.last_run_result.finish_reason.value == 'FAILED'
            assert fixture.run._stop_publication_failed
            assert StateEvent.STOP not in order
        else:
            assert order.index(StateEvent.START) < order.index(StateEvent.STOP) < order.index('executor_closed')
        allow_unwind.set()
        runner.join(3)
        assert not runner.is_alive() and fixture.closed == [True]
        expected = 'STOPPED' if enqueue_fails == 'none' else 'FAILED'
        assert fixture.run.last_run_result.finish_reason.value == expected
        assert fixture.run.stop_running().finish_reason.value == expected
        assert order.count(StateEvent.STOP) == (1 if enqueue_fails == 'none' else 0)
        assert stop_calls == [True]
    finally:
        allow_start.set()
        allow_unwind.set()
        runner.join(3)
        pool.shutdown(wait=True)
        fixture.finish()


@pytest.mark.parametrize('register_before', [False, True])
def test_constructor_failure_notifies_real_replacement_and_observers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, register_before: bool) -> None:
    import time

    from one_dragon.base.config.game_account_config import GamePlatformEnum
    from one_dragon.base.controller import macos_vhid, pc_controller_base
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', macos_vhid.MacVirtualHIDMouse)
    original = Path.is_file
    monkeypatch.setattr(Path, 'is_file', lambda path: True if path.name == 'vhid-click-client' else original(path))
    ready, release = Event(), Event()
    writes, outcomes = [], []
    process = SimpleNamespace(poll=lambda: None, stdin=SimpleNamespace(write=lambda line: writes.append(line) or len(line), flush=lambda: None, close=lambda: None))
    monkeypatch.setattr(macos_vhid.subprocess, 'Popen', lambda *args, **kwargs: process)
    count = [0]
    def reply(self: Any, timeout: float) -> str:
        count[0] += 1
        if count[0] == 1:
            ready.set()
            assert release.wait(3)
            return 'READY'
        raise TimeoutError('Fixture constructor CLOSED missing')
    monkeypatch.setattr(macos_vhid.MacVirtualHIDMouse, '_read_line', reply)
    def observe(ok: bool) -> None:
        assert fixture.controller._mac_virtual_hid_lock.acquire(timeout=1)
        fixture.controller._mac_virtual_hid_lock.release()
        outcomes.append(ok)
        with pytest.raises(RunInputRejected):
            fixture.controller._get_mac_virtual_hid_mouse()
    if register_before:
        fixture.controller.on_shutdown_complete(observe)
    context = SimpleNamespace(game_account_config=SimpleNamespace(platform=GamePlatformEnum.PC.value.value),
                              _controller_lock=Lock(), _controller=fixture.controller, _controller_shutting_down=False)
    context._controller_init_failed = lambda *args: ZContext._controller_init_failed(context, *args)
    context._resume_controller_init = lambda *args: ZContext._resume_controller_init(context, *args)
    runner = Thread(target=fixture.start)
    replacement = Thread(target=lambda: ZContext.init_controller(context))
    runner.start()
    try:
        assert ready.wait(2)
        replacement.start()
        until = time.monotonic() + 2
        while not getattr(fixture.controller, '_startup_shutdown', False) and time.monotonic() < until:
            time.sleep(.005)
        assert fixture.controller._startup_shutdown
        release.set()
        runner.join(3)
        replacement.join(3)
        if not register_before:
            fixture.controller.on_shutdown_complete(observe)
        fixture.controller.on_shutdown_complete(lambda ok: outcomes.append(ok))
        assert outcomes == [False, False]
        assert context._controller_init_claim is None and context._controller_init_error == 'controller_cleanup_failed'
        assert fixture.controller._mac_virtual_hid_mouse is not None and writes == ['quit\n']
        assert fixture.run.is_context_stop
    finally:
        release.set()
        runner.join(3)
        if replacement.ident is not None:
            replacement.join(3)
        fixture.finish()


@pytest.mark.parametrize('enqueue_fails', [False, True])
def test_full_unmanaged_shutdown_keeps_cleanup_after_stop_enqueue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enqueue_fails: bool) -> None:
    patch_global_cleanup(monkeypatch)
    fixture = Initializer(tmp_path, monkeypatch, guarded=False, existing=False)
    fixture.controller.keyboard_controller = SimpleNamespace(reset=lambda: None)
    fixture.controller.screenshot_controller.cleanup = lambda: None
    pool = ThreadPoolExecutor(max_workers=1)
    order, remaining = [], []
    def submit(callback: Any, item: Any) -> Any:
        if enqueue_fails and item.event_id == StateEvent.STOP:
            raise RuntimeError('Fixture ordinary event enqueue failed')
        order.append(item.event_id)
        return pool.submit(callback, item)
    monkeypatch.setattr(context_event_bus, '_od_event_bus_executor', SimpleNamespace(submit=submit, shutdown=pool.shutdown))
    bus = ContextEventBus()
    for event in (StateEvent.START, StateEvent.PAUSE, StateEvent.STOP):
        bus.listen_event(event, lambda item: None)
    fixture.run.event_bus = bus
    context = SimpleNamespace(_controller_lock=Lock(), _controller=fixture.controller, controller=fixture.controller,
                              run_context=fixture.run, _stop_btn_listener=lambda: None,
                              one_dragon_config=SimpleNamespace(clear_temp_instance_indices=lambda: None),
                              push_service=SimpleNamespace(after_app_shutdown=lambda: remaining.append('push')),
                              debug_trace_bus=SimpleNamespace(clear=lambda: remaining.append('debug')))
    context._begin_controller_shutdown = lambda: OneDragonContext._begin_controller_shutdown(context)
    fixture.run.ctx = context
    try:
        assert fixture.start()
        OneDragonContext.after_app_shutdown(context)
        assert remaining == ['push', 'debug'] and fixture.closed == [True]
        assert fixture.run.is_context_stop
        assert fixture.run.last_run_result.finish_reason.value == ('FAILED' if enqueue_fails else 'STOPPED')
    finally:
        pool.shutdown(wait=True)
        fixture.finish()


def test_shutdown_teardown_intent_precedes_native_owner_callback() -> None:
    observed = []
    controller = SimpleNamespace(_managed_run_input=object())
    run = SimpleNamespace(fence_application_shutdown=lambda: lambda: observed.append(controller._deferred_shutdown))
    context = SimpleNamespace(_controller_lock=Lock(), _controller=controller, run_context=run)
    OneDragonContext._begin_controller_shutdown(context)
    assert observed == [True]


def test_failed_start_enqueue_aborts_exact_resources_without_claiming_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    pool = ThreadPoolExecutor(max_workers=1)
    pool.shutdown(wait=True)
    monkeypatch.setattr(context_event_bus, '_od_event_bus_executor', pool)
    bus = ContextEventBus()
    bus.listen_event(StateEvent.START, lambda item: pytest.fail('Failed START was delivered'))
    fixture.run.event_bus = bus
    try:
        assert not fixture.start() and fixture.run.is_context_stop
        assert fixture.run.last_run_result.finish_reason.value == 'FAILED'
        assert fixture.run._stop_publication_failed and fixture.request.stopped.is_set()
        assert fixture.closed == [True] and fixture.controller._mac_virtual_hid_mouse is None
    finally:
        fixture.finish()


def test_denied_release_cannot_focus_before_exact_helper_lookup() -> None:
    controller, writes = make_controller()
    focus = []
    controller.game_win = SimpleNamespace(is_win_active=True, active=lambda: focus.append(True))
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    controller.register_run_input(owner, token)
    assert owner.open_launch(token)
    with bind_run_input(owner, token):
        controller.btn_press('a')
    OneDragonContext._begin_controller_shutdown(SimpleNamespace(_controller_lock=Lock(), _controller=controller, run_context=None))
    controller.game_win.is_win_active = False
    foreign = RunInputAdmission()
    foreign_token = foreign.start()
    cleanup = foreign.close(foreign_token)
    try:
        with bind_run_cleanup(cleanup), bind_run_input(owner, token), pytest.raises(RunInputRejected):
            controller.btn_release('a')
        assert not focus and len(writes) == 1
        exact = owner.close(token)
        with bind_run_cleanup(exact):
            controller.btn_release('a')
        exact.finish()
        assert not focus and len(writes) == 2
    finally:
        cleanup.finish()


def test_detached_cleanup_cannot_create_helper_or_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.controller import pc_controller_base
    controller, _ = make_controller()
    controller._mac_virtual_hid_mouse = None
    controller.game_win = SimpleNamespace(is_win_active=False, active=lambda: pytest.fail('Cleanup focused a window'))
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', lambda: pytest.fail('Cleanup created a helper'))
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    controller.register_run_input(owner, token)
    assert owner.open_launch(token)
    controller._managed_run_input = None
    cleanup = owner.close(token)
    try:
        with bind_run_cleanup(cleanup), pytest.raises(RunInputRejected):
            controller.btn_release('ctrl')
    finally:
        cleanup.finish()
