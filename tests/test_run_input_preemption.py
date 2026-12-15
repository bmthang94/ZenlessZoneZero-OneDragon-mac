import time
from concurrent.futures import Future
from contextlib import suppress
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.operator import (
    ConditionalOperator,
    _QueuedTrigger,
)
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.operation.run_input_admission import RunInputAdmission


def make_operator(fail: bool = False, publish: bool = False) -> tuple[ConditionalOperator, Event, Event, dict[str, StateRecord], list[str]]:
    owner = RunInputAdmission()
    token = owner.start()
    run_stop = Event()
    entered, proceed = Event(), Event()
    live: dict[str, StateRecord] = {}
    started: list[str] = []
    op = object.__new__(ConditionalOperator)
    op.is_running = True
    op._run_stop = run_stop
    op._task_lock = Lock()
    op._input_admission = owner
    op._input_token = token
    op._managed_stop_token = token
    op._managed_preemption = None
    op._pending_triggers = {}
    op._task_future = Future()
    op.last_trigger_time = {}
    op.current_execution_info = SimpleNamespace(priority=0)
    op.running_executor_cnt = SimpleNamespace(set=lambda value: None)
    op.state_record_service = SimpleNamespace(
        is_current_event=lambda record, states, now, deferred: live.get(record.state_name) is record,
        invalidate_pending_updates=lambda: None,
    )
    op.trigger_2_scene = {
        'first': SimpleNamespace(priority=1, interval_seconds=0, usage_states=set()),
        'second': SimpleNamespace(priority=2, interval_seconds=0, usage_states=set()),
    }
    op._match_scene = lambda scene, now: (SimpleNamespace(priority=scene.priority, expr_display='test'), True)
    op._emit_debug_decision = lambda **kwargs: None
    op._on_task_done = lambda future: None

    def start(info: object, scene_id: int, trigger_time: float) -> Future[bool]:
        started.append(info.trigger)
        future: Future[bool] = Future()
        future.set_result(True)
        return future

    op._start_task = start

    class Releasing(AtomicOp):
        def stop(self) -> None:
            assert op._task_lock.acquire(blocking=False)
            op._task_lock.release()
            if publish:
                submit(op, live, 'second')
            entered.set()
            assert proceed.wait(3)
            if fail:
                raise RuntimeError('release failed')

    executor = OperationExecutor([Releasing('hold')], 0, owner, token, managed_cleanup=True)
    executor.running = True
    executor._current_op = executor.op_list[0]
    op.running_executor = executor
    return op, entered, proceed, live, started


def submit(op: ConditionalOperator, live: dict[str, StateRecord], name: str) -> StateRecord:
    record = StateRecord(name, time.time())
    live[name] = record
    op._trigger_scene(name, _QueuedTrigger(op._run_stop, record, False))
    return record


def test_managed_preemption_rechecks_priority_after_release() -> None:
    op, entered, proceed, live, started = make_operator()
    submit(op, live, 'first')
    try:
        assert entered.wait(2)
        submit(op, live, 'second')
        assert not started
        assert op._input_admission.acquire(op._input_token) is None
    finally:
        proceed.set()
    deadline = time.monotonic() + 3
    while not started and time.monotonic() < deadline:
        Event().wait(0.01)
    assert started == ['second']
    lease = op._input_admission.acquire(op._input_token)
    assert lease is not None
    lease.release()


def test_release_can_publish_a_higher_priority_trigger() -> None:
    op, entered, proceed, live, started = make_operator(publish=True)
    submit(op, live, 'first')
    try:
        assert entered.wait(2)
        assert not started
    finally:
        proceed.set()
    deadline = time.monotonic() + 3
    while not started and time.monotonic() < deadline:
        Event().wait(0.01)
    assert started == ['second']


def test_duplicate_preemption_continuation_cannot_run_twice() -> None:
    op, entered, proceed, live, started = make_operator()
    record = submit(op, live, 'first')
    assert entered.wait(2)
    preemption = op._managed_preemption
    proceed.set()
    deadline = time.monotonic() + 3
    while not started and time.monotonic() < deadline:
        Event().wait(0.01)
    assert started == ['first']
    op._trigger_scene('first', _QueuedTrigger(op._run_stop, record, True, preemption))
    assert started == ['first']


@pytest.mark.parametrize('case', ['stale', 'stop', 'failure'])
def test_managed_preemption_drops_stale_or_failed_continuation(case: str) -> None:
    op, entered, proceed, live, started = make_operator(fail=case == 'failure')
    submit(op, live, 'first')
    try:
        assert entered.wait(2)
        if case == 'stale':
            live.clear()
        elif case == 'stop':
            with op._task_lock:
                op._end_run()
    finally:
        proceed.set()
    preemption = op._managed_preemption
    if preemption is not None:
        with suppress(RuntimeError):
            preemption.ticket.result(timeout=3)
    Event().wait(0.1)
    assert not started
    if case == 'failure':
        assert op._input_admission.failed(op._input_token)


def test_preemption_waits_for_earlier_admitted_work_before_resuming() -> None:
    op, entered, proceed, live, started = make_operator()
    lease = op._input_admission.acquire(op._input_token)
    assert lease is not None
    submit(op, live, 'first')
    assert entered.wait(2)
    preemption = op._managed_preemption
    proceed.set()
    preemption.ticket.result(timeout=3)
    assert not started
    assert op._input_admission.acquire(op._input_token) is None
    lease.release()
    deadline = time.monotonic() + 3
    while not started and time.monotonic() < deadline:
        Event().wait(0.01)
    assert started == ['first']


def test_stop_while_waiting_for_admitted_work_never_resumes() -> None:
    op, entered, proceed, live, started = make_operator()
    lease = op._input_admission.acquire(op._input_token)
    assert lease is not None
    submit(op, live, 'first')
    assert entered.wait(2)
    preemption = op._managed_preemption
    proceed.set()
    preemption.ticket.result(timeout=3)
    with op._task_lock:
        op._end_run()
    lease.release()
    Event().wait(0.1)
    assert not started


def test_expired_higher_priority_cue_leaves_valid_lower_cue() -> None:
    op, entered, proceed, live, started = make_operator()
    submit(op, live, 'first')
    assert entered.wait(2)
    submit(op, live, 'second')
    del live['second']
    proceed.set()
    deadline = time.monotonic() + 3
    while not started and time.monotonic() < deadline:
        Event().wait(0.01)
    assert started == ['first']


def test_preemption_rechecks_scene_conditions_after_release() -> None:
    op, entered, proceed, live, started = make_operator()
    submit(op, live, 'first')
    assert entered.wait(2)
    op._match_scene = lambda scene, now: (None, True)
    preemption = op._managed_preemption
    proceed.set()
    preemption.ticket.result(timeout=3)
    Event().wait(0.1)
    assert not started


def test_cleanup_without_trigger_releases_slot_for_fallback() -> None:
    from one_dragon.base.conditional_operation.operator import _ManagedPreemption

    op, entered, proceed, live, started = make_operator()
    counts: list[int] = []
    op.running_executor_cnt = SimpleNamespace(set=counts.append)
    with op._task_lock:
        executor = op.running_executor
        ticket, claim = executor.claim_managed_stop()
        placeholder: Future[bool] = Future()
        preemption = _ManagedPreemption(op._run_stop, executor, ticket, claim, placeholder)
        op._managed_preemption = preemption
        op._task_future = placeholder
    op._start_managed_preemption(preemption)
    assert entered.wait(2)
    assert op._task_future is placeholder
    proceed.set()
    deadline = time.monotonic() + 3
    while op._task_future is not None and time.monotonic() < deadline:
        Event().wait(0.01)
    assert op._task_future is None
    assert op.running_executor is None
    assert counts == [0]
    assert not started and not live
