"""Exercise fixed wait cancellation on the real operation pool with bounded cleanup."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import TYPE_CHECKING

import pytest
from test_combo_observations import Session
from test_combo_trigger_consistency import FLAG, FLASH, load

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.auto_battle.atomic_op.wait import AtomicWait

if TYPE_CHECKING:
    from pathlib import Path


def fixed(seconds: float) -> AtomicWait:
    return AtomicWait(OperationDef({'op_name': AtomicWait.OP_NAME, 'seconds': seconds}))


class Suffix(AtomicOp):
    def __init__(self) -> None:
        super().__init__('suffix')
        self.called = Event()

    def execute(self) -> None:
        self.called.set()


class DelayedWait:
    """Pause a submitted worker before it enters the native wait."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = Event()
        self.resume = Event()
        self.done = Event()
        self.action: AtomicOp | None = None
        execute = AtomicWait.execute

        def delay(action: AtomicWait) -> None:
            if action.wait_seconds != 99 or self.entered.is_set():
                execute(action)
                return
            self.entered.set()
            assert self.resume.wait(2)
            try:
                execute(action)
            finally:
                self.done.set()

        monkeypatch.setattr(AtomicWait, 'execute', delay)

    def capture(self, run: OperationExecutor) -> None:
        assert self.entered.wait(1)
        with run._op_lock:
            self.action = run._current_op
            assert self.action is not None

    def finish(self) -> None:
        self.resume.set()
        try:
            assert self.done.wait(0.3), 'A cancelled wait still occupies a worker'
        finally:
            if self.action is not None:
                self.action.stop()
                assert self.done.wait(1)


def test_early_stop_releases_the_worker_and_skips_the_suffix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delay = DelayedWait(monkeypatch)
    suffix = Suffix()
    run = OperationExecutor([fixed(99), suffix], time.time())
    result = run.run_async()
    try:
        delay.capture(run)
        assert not run.stop()
        assert run.stop()
        assert not result.result(timeout=1)
    finally:
        delay.finish()
    assert not suffix.called.is_set()


def test_auto_guard_flash_preempts_the_queued_idle_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    session = Session(tmp_path)
    session.battle.stop_context = lambda: None
    delay = DelayedWait(monkeypatch)
    service = session.battle.state_record_service
    flag = Event()
    publish = service._update_state_recorder

    def watch(record: StateRecord) -> None:
        publish(record)
        if record.state_name == FLAG and not record.is_clear:
            flag.set()

    monkeypatch.setattr(service, '_update_state_recorder', watch)
    op = load(session, 'stock')
    try:
        assert delay.entered.wait(1)
        with op._task_lock:
            idle = op.running_executor
            assert idle.running
        delay.capture(idle)
        service.update_state(StateRecord(FLASH, time.time()))
        assert flag.wait(1)
        with op._task_lock:
            assert not idle.running
            assert op.current_execution_info.trigger == FLASH
    finally:
        op.dispose()
        delay.finish()


@pytest.mark.parametrize('direct', [True, False])
def test_wait_duration_and_repeat_after_stop(direct: bool) -> None:
    operation = fixed(0.03)
    for _ in range(2):
        operation.stop()
        start = time.monotonic()
        if direct:
            operation.execute()
        else:
            assert (
                OperationExecutor([operation], time.time())
                .run_async()
                .result(timeout=1)
            )
        assert time.monotonic() - start >= 0.025


def watch_wait(operation: AtomicWait) -> Event:
    entered = Event()
    wait = operation._stop_event.wait

    def observe(timeout: float | None = None) -> bool:
        entered.set()
        return wait(timeout)

    operation._stop_event.wait = observe
    return entered


def test_stop_during_direct_wait() -> None:
    operation = fixed(1)
    entered = watch_wait(operation)
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(operation.execute)
        assert entered.wait(0.5)
        operation.stop()
        worker.result(timeout=0.3)


def test_late_worker_cannot_cancel_the_new_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delay = DelayedWait(monkeypatch)
    operation = fixed(99)
    old = OperationExecutor([operation], time.time())
    result = old.run_async()
    fresh = OperationExecutor([operation], time.time())
    try:
        delay.capture(old)
        assert not old.stop()
        assert not result.result(timeout=1)
        entered = watch_wait(operation)
        new_result = fresh.run_async()
        assert entered.wait(1)
        delay.finish()
        assert not new_result.done()
        assert fresh.running
    finally:
        delay.resume.set()
        old.stop()
        fresh.stop()
    assert not new_result.result(timeout=1)


def test_repeated_interruptions_do_not_shorten_the_next_run() -> None:
    operation = fixed(0.1)
    suffix = Suffix()
    for _ in range(5):
        entered = watch_wait(operation)
        run = OperationExecutor([operation, suffix], time.time())
        result = run.run_async()
        assert entered.wait(1)
        with run._op_lock:
            worker = run._worker
        assert not run.stop()
        assert not result.result(timeout=1)
        worker.result(timeout=1)
        assert not suffix.called.is_set()

    started = time.monotonic()
    assert (
        OperationExecutor([operation, suffix], time.time())
        .run_async()
        .result(timeout=1)
    )
    assert time.monotonic() - started >= 0.09
    assert suffix.called.is_set()


def test_direct_stop_releases_all_direct_callers_but_not_a_queued_execution() -> None:
    operation = fixed(1)
    with ThreadPoolExecutor(3) as pool:
        first_started = watch_wait(operation)
        first = pool.submit(operation.execute)
        assert first_started.wait(0.5)
        second_started = watch_wait(operation)
        second = pool.submit(operation.execute)
        assert second_started.wait(0.5)
        queued_started = watch_wait(operation)
        queued = operation.for_execution()
        worker = pool.submit(queued.execute)
        try:
            assert queued_started.wait(0.5)
            operation.stop()
            first.result(timeout=0.3)
            second.result(timeout=0.3)
            assert not worker.done()
        finally:
            queued.stop()
        worker.result(timeout=0.3)
