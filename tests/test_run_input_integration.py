from threading import Event, Lock, RLock, Thread
from types import SimpleNamespace

import pytest

from one_dragon.base.operation.run_input_admission import RunInputAdmission
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator


def test_fallback_rejects_dispatch_after_stop_returns() -> None:
    entered, proceed = Event(), Event()
    calls: list[str] = []

    class Battle:
        ctx = SimpleNamespace(controller=SimpleNamespace(normal_attack=lambda: calls.append('input')))

        @property
        def last_check_in_battle(self) -> bool:
            entered.set()
            assert proceed.wait(3)
            return True

    op = AutoBattleOperator.__new__(AutoBattleOperator)
    op.ctx = Battle()
    op.is_running = True
    op.running_executor_cnt = SimpleNamespace(get=lambda: 0)
    op.fallback_attack_enabled = True
    op._last_fallback_attack_time = 0
    op._lifecycle_lock = RLock()
    op._pending_start = None
    op._periodic_generation = 0
    op._stop_event = Event()
    op._task_lock = Lock()
    op.running_executor = None
    op._pending_triggers = {}
    op._run_stop = Event()
    op.state_record_service = SimpleNamespace(invalidate_pending_updates=lambda: None)
    op._input_admission = RunInputAdmission()
    op._input_token = op._input_admission.start()
    worker = Thread(target=op._on_normal_scene_idle, args=(0, op._input_token))
    worker.start()
    try:
        assert entered.wait(3)
        op.stop_running()
        assert not op.is_running and not calls
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert calls == []


def test_stop_returns_before_detached_operation_worker_finishes() -> None:
    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )

    entered, release, exited = Event(), Event(), Event()

    class FakeNative(AtomicOp):
        def execute(self) -> None:
            entered.set()
            assert release.wait(3)
            exited.set()

    owner = RunInputAdmission()
    token = owner.start()
    run = OperationExecutor([FakeNative('fake input')], 0, owner, token)
    outer = run.run_async()
    observed_outer = Event()
    outer.add_done_callback(lambda _: observed_outer.set())
    try:
        assert entered.wait(3)
        drained = Event()
        with run._op_lock:
            assert run._worker is not None
            run._worker.add_done_callback(lambda _: drained.set())
        cleanup = owner.close(token)
        assert cleanup is not None
        assert run.stop() is False
        cleanup.finish()
        assert owner.start() is None
        assert run._worker is None
        assert not exited.is_set()
        assert outer.result(timeout=2) is False
        assert observed_outer.wait(2)
        assert owner.failed(token)
        assert not exited.is_set()
    finally:
        release.set()
    assert exited.wait(3)
    assert drained.wait(3)
    assert owner.start() is not None


def test_periodic_lock_rejects_dispatch_after_stop_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    from zzz_od.auto_battle import auto_battle_operator as module

    entered, proceed = Event(), Event()
    calls: list[str] = []

    class Operator(AutoBattleOperator):
        @property
        def auto_lock_interval(self) -> int:
            self._interval_reads += 1
            if self._interval_reads == 2:
                entered.set()
                assert proceed.wait(3)
            return 1

    class FakeLock:
        def __init__(self, context: object) -> None:
            pass

        def execute(self) -> None:
            calls.append('input')

    class FakeTurn:
        def __init__(self, context: object, distance: float) -> None:
            pass

    monkeypatch.setattr(module, 'AtomicBtnLock', FakeLock)
    monkeypatch.setattr(module, 'AtomicTurn', FakeTurn)
    op = Operator.__new__(Operator)
    op.ctx = SimpleNamespace(last_check_in_battle=True)
    op.is_running = True
    op._interval_reads = 0
    op.auto_turn_interval = 0
    op.last_lock_time = 0
    op._lifecycle_lock = RLock()
    op._pending_start = None
    op._periodic_generation = 1
    op._input_admission = RunInputAdmission()
    op._input_token = op._input_admission.start()
    op._periodic_tokens = {1: op._input_token}
    op._stop_event = Event()
    op._task_lock = Lock()
    op.running_executor = None
    op._pending_triggers = {}
    op._run_stop = Event()
    op.state_record_service = SimpleNamespace(invalidate_pending_updates=lambda: None)
    worker = Thread(target=op.operate_periodically, args=(1,))
    worker.start()
    try:
        assert entered.wait(3)
        op.stop_running()
        assert not op.is_running and not calls
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert calls == []


def test_admitted_fallback_stays_owned_after_stop_without_blocking() -> None:
    entered, release = Event(), Event()
    completed: list[str] = []

    def attack() -> None:
        entered.set()
        assert release.wait(3)
        completed.append('finished')

    op = AutoBattleOperator.__new__(AutoBattleOperator)
    op.ctx = SimpleNamespace(last_check_in_battle=True, ctx=SimpleNamespace(
        controller=SimpleNamespace(normal_attack=attack),
    ))
    op.is_running = True
    op.running_executor_cnt = SimpleNamespace(get=lambda: 0)
    op.fallback_attack_enabled = True
    op._last_fallback_attack_time = 0
    op._lifecycle_lock = RLock()
    op._pending_start = None
    op._periodic_generation = 0
    op._stop_event = Event()
    op._task_lock = Lock()
    op.running_executor = None
    op._pending_triggers = {}
    op._run_stop = Event()
    op.state_record_service = SimpleNamespace(invalidate_pending_updates=lambda: None)
    op._input_admission = RunInputAdmission()
    op._input_token = op._input_admission.start()
    worker = Thread(target=op._on_normal_scene_idle, args=(0, op._input_token))
    worker.start()
    try:
        assert entered.wait(3)
        op.stop_running()
        assert not completed
        assert op._input_admission.start() is None
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive()
    assert completed == ['finished']
    assert op._input_admission.start() is not None


def test_old_fallback_token_cannot_use_a_new_run() -> None:
    calls: list[str] = []
    op = AutoBattleOperator.__new__(AutoBattleOperator)
    op.ctx = SimpleNamespace(last_check_in_battle=True, ctx=SimpleNamespace(
        controller=SimpleNamespace(normal_attack=lambda: calls.append('input')),
    ))
    op.is_running = True
    op.running_executor_cnt = SimpleNamespace(get=lambda: 0)
    op.fallback_attack_enabled = True
    op._last_fallback_attack_time = 0
    op._input_admission = RunInputAdmission()
    old_token = op._input_admission.start()
    cleanup = op._input_admission.close(old_token)
    assert cleanup is not None
    cleanup.finish()
    op._input_token = op._input_admission.start()
    assert op._input_token is not None and op._input_token is not old_token
    op._on_normal_scene_idle(0, old_token)
    assert not calls
    assert op._last_fallback_attack_time == 0
    op._on_normal_scene_idle(0, op._input_token)
    assert calls == ['input']


def test_rejected_next_operation_releases_previous_async_hold() -> None:
    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )

    preparing, resume = Event(), Event()
    calls: list[str] = []

    class Hold(AtomicOp):
        def __init__(self) -> None:
            super().__init__('hold', async_op=True)

        def execute(self) -> None:
            calls.append('down')

        def stop(self) -> None:
            calls.append('up')

    class Next(AtomicOp):
        def for_execution(self) -> 'Next':
            preparing.set()
            assert resume.wait(3)
            return self

        def execute(self) -> None:
            calls.append('unexpected')

    owner = RunInputAdmission()
    token = owner.start()
    run = OperationExecutor([Hold(), Next('next')], 0, owner, token)
    future = run.run_async()
    try:
        assert preparing.wait(3)
        cleanup = owner.close(token)
        assert cleanup is not None
    finally:
        resume.set()
    assert future.result(timeout=3) is False
    assert calls == ['down', 'up']
    assert not owner.failed(token)
    cleanup.finish()


def test_failed_outer_submission_retains_run_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from one_dragon.base.conditional_operation import operation_executor
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )

    owner = RunInputAdmission()
    token = owner.start()
    executor = ThreadPoolExecutor(max_workers=1)
    executor.shutdown()
    monkeypatch.setattr(operation_executor, '_od_op_task_executor', executor)
    run = OperationExecutor([], 0, owner, token)
    with pytest.raises(RuntimeError, match='shutdown'):
        run.run_async()
    assert owner.failed(token)
    cleanup = owner.close(token)
    assert cleanup is not None
    cleanup.finish()


def test_periodic_input_retries_after_managed_preemption(monkeypatch: pytest.MonkeyPatch) -> None:
    from zzz_od.auto_battle import auto_battle_operator as module

    fired = Event()

    class Operator(AutoBattleOperator):
        @property
        def auto_lock_interval(self) -> int:
            return 1

    class FakeLock:
        def __init__(self, context: object) -> None:
            pass

        def execute(self) -> None:
            fired.set()

    class FakeTurn:
        def __init__(self, context: object, distance: float) -> None:
            pass

    monkeypatch.setattr(module, 'AtomicBtnLock', FakeLock)
    monkeypatch.setattr(module, 'AtomicTurn', FakeTurn)
    op = Operator.__new__(Operator)
    op.ctx = SimpleNamespace(last_check_in_battle=True)
    op.is_running = True
    op.auto_turn_interval = 0
    op.last_lock_time = 0
    op._lifecycle_lock = RLock()
    op._periodic_generation = 1
    op._input_admission = RunInputAdmission()
    op._input_token = op._input_admission.start()
    op._periodic_tokens = {1: op._input_token}
    op._stop_event = Event()
    assert op._input_admission.pause(op._input_token)
    worker = Thread(target=op.operate_periodically, args=(1,))
    worker.start()
    try:
        assert not fired.wait(0.25)
        assert op._input_admission.resume(op._input_token)
        assert fired.wait(2)
    finally:
        op._stop_event.set()
        op.is_running = False
        worker.join(3)
    assert not worker.is_alive()
