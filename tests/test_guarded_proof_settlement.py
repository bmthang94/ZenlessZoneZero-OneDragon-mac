"""Keep exact shutdown and software settlement ahead of consumable terminal proof."""
import os
import time
from concurrent.futures import Future
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from test_guarded_review_regressions import managed
from test_run_input_managed_launch import prepare

from one_dragon.base.operation import context_event_bus
from one_dragon.base.operation.application.application_run_context import (
    ApplicationRunContextStateEventEnum as StateEvent,
)
from one_dragon.base.operation.context_event_bus import ContextEventBus
from one_dragon.base.operation.guarded_trace_evidence import accepted, snapshot
from one_dragon.base.operation.one_dragon_context import OneDragonContext
from zzz_od.auto_battle.managed_run_trace import ManagedRunTrace
from zzz_od.context.zzz_context import ZContext

pytest_plugins = ('test_combo_observations',)


def positive(path: Path, trigger: float) -> bool:
    return accepted(path, (*snapshot(path)[:2], 0), os.getpid(), trigger - 1, trigger, 3)


@pytest.mark.parametrize('phase', ['before_fsync', 'before_rename'])
@pytest.mark.parametrize('outer', [False, True])
@pytest.mark.parametrize('fails', [False, True])
def test_first_shutdown_during_retired_finalization_requires_exact_close(session: Any, tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch, outer: bool, fails: bool, phase: str) -> None:
    battle, _, _, peer, run, _, path = managed(session, tmp_path)
    battle.resume_auto_battle()
    controller = battle.ctx.controller
    controller.btn_controller = SimpleNamespace(reset=lambda: None)
    controller.screenshot_controller = SimpleNamespace(cleanup=lambda: None)
    prepared, proceed, closing, release = Event(), Event(), Event(), Event()
    original = ManagedRunTrace.finalize
    def finalize(trace: ManagedRunTrace, *args: Any, **kwargs: Any) -> None:
        def barrier() -> None:
            prepared.set()
            assert proceed.wait(3)
        if phase == 'before_fsync':
            barrier()
        else:
            publish = kwargs['publish']
            def wait_before_rename(seal: Any) -> None:
                barrier()
                publish(seal)
            kwargs['publish'] = wait_before_rename
        original(trace, *args, **kwargs)
    def close() -> None:
        closing.set()
        assert release.wait(3)
        if fails:
            raise TimeoutError('Fixture exact close failed')
    monkeypatch.setattr(ManagedRunTrace, 'finalize', finalize)
    controller._mac_virtual_hid_mouse.close = close
    def barrier() -> None:
        raise InterruptedError('Fixture first-entry barrier')
    ctx = SimpleNamespace(_controller_lock=Lock(), _controller=controller, run_context=run,
                          telemetry=SimpleNamespace(shutdown=barrier), _stop_btn_listener=barrier)
    ctx._begin_controller_shutdown = lambda: OneDragonContext._begin_controller_shutdown(ctx)
    trigger = time.monotonic()
    battle.stop_auto_battle()
    try:
        assert prepared.wait(2) and controller._managed_run_input is None
        with pytest.raises(InterruptedError):
            (ZContext.after_app_shutdown if outer else OneDragonContext.after_app_shutdown)(ctx)
        proceed.set()
        assert closing.wait(1), 'Shutdown intent was lost after enrollment retirement'
        assert not positive(path, trigger)
        assert not battle._managed_drain_future.done()
    finally:
        proceed.set()
        release.set()
    assert battle._managed_drain_future.result(3) is not fails
    assert positive(path, trigger) is not fails
    peer.close()
    run._executor.shutdown(wait=True)


@pytest.mark.parametrize('event', [StateEvent.PAUSE, StateEvent.STOP])
@pytest.mark.parametrize('fails', [False, True])
def test_native_proof_waits_for_real_software_stop_enqueue(session: Any, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch, event: str, fails: bool) -> None:
    battle, _, request, peer, run, _, path = managed(session, tmp_path)
    controller = battle.ctx.controller
    controller.init_before_context_run = lambda: True
    assert run.start_running(request)
    entered, release = Event(), Event()
    bus = ContextEventBus()
    for kind in (StateEvent.PAUSE, StateEvent.STOP):
        bus.listen_event(kind, lambda item: None)
    run.event_bus = bus
    def enqueue(callback: Any, item: Any) -> Future[Any]:
        if item.event_id == event:
            entered.set()
            assert release.wait(3)
            if fails:
                raise RuntimeError('Fixture software enqueue failed')
        return Future()
    monkeypatch.setattr(context_event_bus, '_od_event_bus_executor', SimpleNamespace(submit=enqueue))
    battle.resume_auto_battle()
    trigger = time.monotonic()
    stopper = Thread(target=run.stop_running)
    stopper.start()
    try:
        assert entered.wait(2)
        battle._managed_cleanup_future.result(2)
        # Native releases settle independently, but software publication is unresolved.
        with pytest.raises(TimeoutError):
            battle._managed_drain_future.result(.15)
        assert not positive(path, trigger), 'Pending software Stop became consumable proof'
    finally:
        release.set()
        stopper.join(3)
    assert battle._managed_drain_future.result(3) is not fails
    assert positive(path, trigger) is not fails
    peer.close()
    run._executor.shutdown(wait=True)


@pytest.mark.parametrize('fails', [False, True])
def test_aborted_enrollment_transfers_deferred_shutdown_once(session: Any, fails: bool) -> None:
    controller, _, _ = prepare(session)
    battle = session.battle
    controller.btn_controller = SimpleNamespace(reset=lambda: None)
    controller.screenshot_controller = SimpleNamespace(cleanup=lambda: None)
    entered, release = Event(), Event()
    calls, outcomes = [], []
    register = controller.register_run_input
    def enroll(*args: Any) -> None:
        register(*args)
        entered.set()
        assert release.wait(3)
    def close() -> None:
        calls.append('close')
        if fails:
            raise TimeoutError('Fixture abort close failed')
    controller._mac_virtual_hid_mouse.close = close
    controller.register_run_input = enroll
    runner = Thread(target=battle.resume_auto_battle)
    runner.start()
    try:
        assert entered.wait(2)
        battle.stop_auto_battle()
        assert controller.cleanup_after_app_shutdown() is False
        controller.on_shutdown_complete(outcomes.append)
    finally:
        release.set()
        runner.join(3)
    controller.on_shutdown_complete(outcomes.append)
    assert calls == ['close'] and outcomes == [not fails, not fails]
    if fails:
        assert controller._shutdown_helper is not None
    assert controller._managed_run_input is None


def test_unresolved_software_stop_expires_without_seal(session: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    battle, _, request, peer, run, _, path = managed(session, tmp_path)
    battle.ctx.controller.init_before_context_run = lambda: True
    assert run.start_running(request)
    entered, release = Event(), Event()
    bus = ContextEventBus()
    bus.listen_event(StateEvent.PAUSE, lambda item: None)
    run.event_bus = bus
    def enqueue(*args: Any) -> Future[Any]:
        entered.set()
        assert release.wait(6)
        return Future()
    monkeypatch.setattr(context_event_bus, '_od_event_bus_executor', SimpleNamespace(submit=enqueue))
    battle.resume_auto_battle()
    trigger = time.monotonic()
    stopper = Thread(target=run.stop_running)
    stopper.start()
    try:
        assert entered.wait(2)
        battle._managed_cleanup_future.result(2)
        assert battle._managed_drain_future.result(4) is False
        assert not positive(path, trigger) and not path.with_name(path.name + '.finalized').exists()
    finally:
        release.set()
        stopper.join(3)
        peer.close()
        run._executor.shutdown(wait=True)
    assert not path.with_name(path.name + '.finalized').exists()


@pytest.mark.parametrize('fails', [False, True])
def test_delayed_aborted_retirement_transfers_the_exact_shutdown_owner(session: Any, fails: bool) -> None:
    controller, _, operator = prepare(session)
    battle = session.battle
    controller.btn_controller = SimpleNamespace(reset=lambda: None)
    controller.screenshot_controller = SimpleNamespace(cleanup=lambda: None)
    leases, closes, outcomes = [], [], []
    def deny_start(**kwargs: Any) -> bool:
        leases.append(battle.input_admission.acquire(operator._input_token))
        assert controller.cleanup_after_app_shutdown() is False
        controller.on_shutdown_complete(outcomes.append)
        return False
    def close() -> None:
        closes.append(True)
        if fails:
            raise TimeoutError('Fixture delayed exact close failed')
    operator.start_running_async = deny_start
    controller._mac_virtual_hid_mouse.close = close
    battle.resume_auto_battle()
    assert not closes and not outcomes and leases[0] is not None
    leases[0].release()
    battle._managed_abort_future.result(2)
    # The idle future wakes before its exact deferred-close continuation returns.
    observed = Event()
    controller.on_shutdown_complete(lambda ok: observed.set())
    assert observed.wait(2)
    controller.on_shutdown_complete(outcomes.append)
    assert closes == [True] and outcomes == [not fails, not fails]


def test_software_settlement_is_exact_and_cannot_be_overwritten() -> None:
    from one_dragon.base.operation.guarded_start import (
        GuardedStartRejected,
        SoftwareStopSettlement,
    )
    owner, other = object(), object()
    proof = SoftwareStopSettlement()
    proof.require(owner)
    with pytest.raises(TimeoutError):
        proof.verify(owner, time.monotonic())
    proof.settle(True)
    proof.settle(False)
    with pytest.raises(GuardedStartRejected):
        proof.verify(other, time.monotonic() + 1)
    proof.verify(owner, time.monotonic() + 1)
    with pytest.raises(GuardedStartRejected):
        proof.require(other)


@pytest.mark.parametrize('fails', [False, True])
def test_a_seal_that_won_before_shutdown_remains_the_earlier_decision(session: Any, tmp_path: Path, fails: bool) -> None:
    battle, _, _, peer, run, _, path = managed(session, tmp_path)
    battle.resume_auto_battle()
    controller = battle.ctx.controller
    controller.btn_controller = SimpleNamespace(reset=lambda: None)
    controller.screenshot_controller = SimpleNamespace(cleanup=lambda: None)
    closes = []
    def close() -> None:
        closes.append(True)
        if fails:
            raise TimeoutError('Fixture later shutdown failure')
    controller._mac_virtual_hid_mouse.close = close
    trigger = time.monotonic()
    battle.stop_auto_battle()
    battle._managed_cleanup_future.result(2)
    assert battle._managed_drain_future.result(2)
    assert positive(path, trigger)
    ctx = SimpleNamespace(_controller_lock=Lock(), _controller=controller, run_context=run)
    OneDragonContext._begin_controller_shutdown(ctx)
    if fails:
        with pytest.raises(TimeoutError):
            controller.cleanup_after_app_shutdown()
    else:
        assert controller.cleanup_after_app_shutdown()
    assert closes == [True] and positive(path, trigger)
    peer.close()
    run._executor.shutdown(wait=True)


def test_settled_software_result_cannot_publish_after_slow_seal_preparation(session: Any, tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    battle, _, request, peer, run, _, path = managed(session, tmp_path)
    controller = battle.ctx.controller
    controller.init_before_context_run = lambda: True
    assert run.start_running(request)
    entered, release = Event(), Event()
    original = ManagedRunTrace.finalize
    def delay(trace: ManagedRunTrace, *args: Any, **kwargs: Any) -> None:
        publish = kwargs['publish']
        def prepared(seal: Any) -> None:
            entered.set()
            assert release.wait(5)
            publish(seal)
        kwargs['publish'] = prepared
        original(trace, *args, **kwargs)
    monkeypatch.setattr(ManagedRunTrace, 'finalize', delay)
    battle.resume_auto_battle()
    run.stop_running()
    try:
        assert entered.wait(2)
        # The software result has succeeded; preparation is the only stalled work.
        remaining = battle._managed_proof_deadline - time.monotonic()
        assert remaining > 0
        assert not release.wait(remaining + .03)
    finally:
        release.set()
    assert battle._managed_drain_future.result(2) is False
    assert not path.with_name(path.name + '.finalized').exists()
    peer.close()
    run._executor.shutdown(wait=True)


def test_stale_software_completion_cannot_settle_or_stop_a_replacement_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_guarded_initializer_capability import Initializer

    from one_dragon.base.operation.application.application_run_context import (
        RunFinishReason,
    )
    from one_dragon.base.operation.guarded_start import GuardedStartRequest
    fixture = Initializer(tmp_path, monkeypatch)
    try:
        assert fixture.start()
        fixture.run.finish_guarded_start(fixture.request)
        replacement = GuardedStartRequest(fixture.request.permit)
        assert fixture.run.register_guarded_start(replacement)
        before = list(fixture.events)
        result = fixture.run._finish_running(fixture.run._create_run_result(RunFinishReason.STOPPED),
                                             guarded_start=fixture.request)
        assert result.finish_reason == RunFinishReason.NOT_STARTED
        assert fixture.run.is_context_running and fixture.events == before
        assert not fixture.request.software_stop._outcome.done()
        assert not replacement.software_stop._outcome.done()
    finally:
        fixture.finish()
