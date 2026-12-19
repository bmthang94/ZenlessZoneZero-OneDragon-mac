"""Exercise the real scene scheduler with temporary presets and intercepted inputs."""

from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from queue import Queue
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from test_combo_conditional_step import BASIC, INTERRUPT, SPECIAL, START, Runtime, guard

from one_dragon.base.conditional_operation import (
    operation_executor,
    operator,
    state_record_service,
)
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Runtime]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    runtime = Runtime(tmp_path)
    yield runtime
    if runtime.battle.auto_op is not None:
        runtime.battle.auto_op.dispose()


def use_normal_scene(op: AutoBattleOperator) -> None:
    op.normal_scene = op.trigger_2_scene.pop(START)
    op.normal_scene.triggers = []
    op.normal_scene.interval_seconds = 0.5


@pytest.mark.parametrize('stage', ['state', 'trigger', 'normal'])
def test_restart_discards_queued_work(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    op = runtime.load(BASIC)
    if stage == 'normal':
        use_normal_scene(op)
    gate, next_run = Event(), Event()
    with ThreadPoolExecutor(max_workers=1) as queue:
        queue.submit(gate.wait, 2)
        monkeypatch.setattr(operator, '_od_conditional_op_executor', queue)
        if stage == 'state':
            monkeypatch.setattr(
                state_record_service, '_state_record_service_executor', queue
            )
        try:
            assert op.start_running_async()
            if stage == 'state':
                runtime.signal(START)
            elif stage == 'trigger':
                op.batch_update_states([StateRecord(START, time.time())])
            drained = queue.submit(lambda: None)
            if stage == 'normal':
                queue.submit(next_run.wait, 2)
            op.stop_running()
            assert op.start_running_async()
            gate.set()
            drained.result(timeout=1)
            if stage == 'state':
                queue.submit(lambda: None).result(timeout=1)
            assert op.running_executor is None
            assert not runtime.calls
        finally:
            gate.set()
            op.stop_running()
            next_run.set()


@pytest.mark.parametrize('normal', [True, False])
def test_completed_future_can_call_back_inline(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, normal: bool
) -> None:
    op = runtime.load(guard())
    if normal:
        use_normal_scene(op)
    run = OperationExecutor.run_async
    callback = op._on_task_done
    completed = Event()

    def finish_first(executor: OperationExecutor) -> Future[bool]:
        future = run(executor)
        assert future.result(timeout=1)
        return future

    def bounded_callback(future: Future[bool]) -> None:
        # Detect self-deadlock without leaving a test worker blocked on regression.
        if op._task_lock.acquire(timeout=0.2):
            op._task_lock.release()
            callback(future)
            completed.set()

    monkeypatch.setattr(OperationExecutor, 'run_async', finish_first)
    monkeypatch.setattr(op, '_on_task_done', bounded_callback)
    assert op.start_running_async()
    if not normal:
        op._trigger_scene(START)
    assert completed.wait(1)
    assert op.running_executor_cnt.get() == 0
    assert runtime.calls == ['suffix']
    op.stop_running()


def test_old_completion_cannot_retire_a_new_hold(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 3}, SPECIAL))
    callbacks: Queue[Future[bool]] = Queue()
    complete = op._on_task_done
    monkeypatch.setattr(op, '_on_task_done', callbacks.put)
    assert op.start_running_async()
    op._trigger_scene(INTERRUPT)
    old = callbacks.get(timeout=1)
    op.stop_running()
    assert op.start_running_async()
    runtime.signal(SPECIAL)
    op._trigger_scene(START)
    assert runtime.held.wait(1)
    complete(old)
    assert op.running_executor_cnt.get() == 1
    op.stop_running()
    complete(callbacks.get(timeout=1))
    assert op.running_executor_cnt.get() == 0
    assert runtime.calls == ['assist', 'hold', 'release']


def test_release_failure_aborts_preemption_and_allows_restart(runtime: Runtime) -> None:
    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.attack(press, press_time, release)
        if release:
            raise RuntimeError('release failed')

    runtime.battle.normal_attack = attack
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 3}, SPECIAL))
    assert op.start_running_async()
    runtime.signal(SPECIAL)
    op._trigger_scene(START)
    assert runtime.held.wait(1)
    drained = Event()
    op.running_executor._worker.add_done_callback(lambda _: drained.set())
    with pytest.raises(RuntimeError, match='release failed'):
        op._trigger_scene(INTERRUPT)
    assert op.running_executor_cnt.get() == 0
    assert op.running_executor is None
    assert not op.is_running
    assert runtime.calls == ['hold', 'release']
    op.stop_running()
    assert drained.wait(1)
    assert op.start_running_async()
    op._trigger_scene(START)
    assert runtime.finished.wait(1)
    assert runtime.calls == ['hold', 'release', 'suffix']


@pytest.mark.parametrize('normal', [False, True])
def test_submit_failure_does_not_leave_a_task(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, normal: bool
) -> None:
    op = runtime.load(BASIC)
    if normal:
        use_normal_scene(op)
    stopped = ThreadPoolExecutor(max_workers=1)
    stopped.shutdown()
    with monkeypatch.context() as patch:
        if normal:
            patch.setattr(operator, '_od_conditional_op_executor', stopped)
            with pytest.raises(RuntimeError):
                op.start_running_async()
        else:
            patch.setattr(operation_executor, '_od_op_task_executor', stopped)
            assert op.start_running_async()
            with pytest.raises(RuntimeError):
                op._trigger_scene(START)
    assert not op.is_running
    assert op.running_executor is None
    assert op.running_executor_cnt.get() == 0
    assert not runtime.calls
    assert op.start_running_async()
    if not normal:
        op._trigger_scene(START)
    assert runtime.finished.wait(1)
    assert runtime.calls == ['tap', 'suffix']


def test_failed_worker_submission_releases_earlier_press(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = runtime.load({'op_name': '按键-普通攻击-按下'}, BASIC)
    pool = operation_executor._od_op_task_executor
    submit = pool.submit
    submissions = 0

    def reject_third(fn: Callable[[], object]) -> Future[object]:
        nonlocal submissions
        submissions += 1
        if submissions == 3:
            raise RuntimeError('worker unavailable')
        return submit(fn)

    callbacks: Queue[Future[bool]] = Queue()
    complete = op._on_task_done

    def observe(future: Future[bool]) -> None:
        complete(future)
        callbacks.put(future)

    monkeypatch.setattr(pool, 'submit', reject_third)
    monkeypatch.setattr(op, '_on_task_done', observe)
    assert op.start_running_async()
    op._trigger_scene(START)
    with pytest.raises(RuntimeError, match='worker unavailable'):
        callbacks.get(timeout=1).result()
    assert not op.is_running
    assert op.running_executor_cnt.get() == 0
    assert runtime.calls == ['hold', 'release']


def test_automatic_release_error_prevents_suffix(runtime: Runtime) -> None:
    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.attack(press, press_time, release)
        if release:
            raise RuntimeError('release failed')

    runtime.battle.normal_attack = attack
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 0.02}, SPECIAL))
    runtime.signal(SPECIAL)
    match = op.trigger_2_scene[START].match_execution(time.time())
    assert match is not None
    executor = OperationExecutor(match.op_list, time.time())
    with pytest.raises(RuntimeError, match='release failed'):
        executor.run_async().result(timeout=1)
    assert not executor.running
    assert runtime.calls == ['hold', 'release']


def test_failed_release_does_not_skip_other_cleanup(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def release_special(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.calls.append('special up' if release else 'special down')
        if release:
            raise RuntimeError('special release failed')

    runtime.battle.special_attack = release_special
    op = runtime.load(
        {'op_name': '按键-特殊攻击-按下'},
        {'op_name': '按键-普通攻击-按下'},
        {'op_name': '等待秒数', 'seconds': 3},
    )
    waiting = Event()
    wait = op.trigger_2_scene[START].handlers[0].op_list[2]
    execute = wait.execute

    def observe_wait() -> None:
        waiting.set()
        execute()

    monkeypatch.setattr(wait, 'execute', observe_wait)
    assert op.start_running_async()
    op._trigger_scene(START)
    assert waiting.wait(1)
    with pytest.raises(RuntimeError, match='special release failed'):
        op.stop_running()
    assert runtime.calls == ['special down', 'hold', 'special up', 'release']
    assert op.running_executor_cnt.get() == 0
    assert op.running_executor is None


def test_rejected_preemption_cannot_leave_a_phantom_owner(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 3}, SPECIAL))
    assert op.start_running_async()
    runtime.signal(SPECIAL)
    op._trigger_scene(START)
    assert runtime.held.wait(1)
    drained = Event()
    op.running_executor._worker.add_done_callback(lambda _: drained.set())
    stopped = ThreadPoolExecutor(max_workers=1)
    stopped.shutdown()
    with monkeypatch.context() as patch:
        patch.setattr(operation_executor, '_od_op_task_executor', stopped)
        with pytest.raises(RuntimeError):
            op._trigger_scene(INTERRUPT)
    assert not op.is_running
    assert op.running_executor is None
    assert op.running_executor_cnt.get() == 0
    assert runtime.calls == ['hold', 'release']
    assert drained.wait(1)
    assert op.start_running_async()
    runtime.signal(START)
    assert runtime.finished.wait(1)
    assert runtime.calls == ['hold', 'release', 'suffix']


def test_failure_blocks_preemption_before_worker_future_is_done(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = RuntimeError('automatic release failed')
    failed, publish, published = Event(), Event(), Event()
    set_exception = Future.set_exception

    def pause(future: Future[object], error: BaseException) -> None:
        if error is failure and not failed.is_set():
            failed.set()
            assert publish.wait(2)
            set_exception(future, error)
            published.set()
        else:
            set_exception(future, error)

    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.attack(press, press_time, release)
        if release:
            raise failure

    runtime.battle.normal_attack = attack
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 0.01}, SPECIAL))
    monkeypatch.setattr(Future, 'set_exception', pause)
    assert op.start_running_async()
    runtime.signal(SPECIAL)
    runtime.signal(START)
    try:
        assert failed.wait(1)
        step = op.running_executor._current_op
        with pytest.raises(RuntimeError, match='automatic release failed'):
            op._trigger_scene(INTERRUPT)
        step.stop()
        assert not op.is_running
        assert op.running_executor is None
        assert op.running_executor_cnt.get() == 0
        assert runtime.calls == ['hold', 'release']
    finally:
        publish.set()
    assert published.wait(1)
    assert op.start_running_async()
    runtime.signal(START)
    assert runtime.finished.wait(1)
    assert runtime.calls == ['hold', 'release', 'suffix']


@pytest.mark.parametrize('fail', [False, True])
def test_stop_during_automatic_release(runtime: Runtime, fail: bool) -> None:
    releasing, finish = Event(), Event()

    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.attack(press, press_time, release)
        if release:
            releasing.set()
            assert finish.wait(2)
            if fail:
                raise RuntimeError('release failed')

    runtime.battle.normal_attack = attack
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 0.01}, SPECIAL))
    assert op.start_running_async()
    runtime.signal(SPECIAL)
    runtime.signal(START)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert releasing.wait(1)
            step = op.running_executor._current_op
            stopped = pool.submit(op.stop_running)
            assert step._cancelled.wait(1)
        finally:
            finish.set()
        if fail:
            with pytest.raises(RuntimeError, match='release failed'):
                stopped.result(timeout=1)
        else:
            stopped.result(timeout=1)
    step.stop()
    assert op.running_executor_cnt.get() == 0
    assert runtime.calls == ['hold', 'release']


@pytest.mark.parametrize(
    'publication', ['single', 'custom', 'batch', 'delayed', 'stopped']
)
def test_restart_during_state_publication(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, publication: str
) -> None:
    battle = runtime.battle
    battle.ctx.auto_battle_context = battle
    battle.start_context_async = battle.stop_context = lambda: None
    service = battle.state_record_service
    update = service._update_state_recorder
    paused, resume = Event(), Event()

    def intercept(record: StateRecord) -> None:
        if publication in ('delayed', 'stopped'):
            paused.set()
            assert resume.wait(2)
        update(record)
        if publication not in ('delayed', 'stopped'):
            paused.set()
            assert resume.wait(2)

    op = runtime.load(BASIC)
    battle.resume_auto_battle()
    if publication == 'stopped':
        battle.stop_auto_battle()
    with (
        ThreadPoolExecutor(max_workers=1) as writer,
        ThreadPoolExecutor(max_workers=1) as callbacks,
    ):
        monkeypatch.setattr(
            state_record_service, '_state_record_service_executor', callbacks
        )
        monkeypatch.setattr(operator, '_od_conditional_op_executor', callbacks)
        monkeypatch.setattr(service, '_update_state_recorder', intercept)
        if publication == 'single':
            old = writer.submit(runtime.signal, START)
        else:
            names = [START, INTERRUPT] if publication == 'batch' else [START]
            old = writer.submit(battle.custom_context.set_state, names, 0, 0, 1, 0)
        try:
            assert paused.wait(1)
            if publication != 'stopped':
                battle.stop_auto_battle()
            battle.resume_auto_battle()
            assert service.get_state_recorder(START).last_record_time == -1
        finally:
            resume.set()
        old.result(timeout=1)
        # Drain the state callbacks, then any scene tasks they submitted.
        for _ in range(2):
            callbacks.submit(lambda: None).result(timeout=1)
        assert service.get_state_recorder(START).last_record_time == -1
        assert service.get_state_recorder(INTERRUPT).last_record_time == -1
        assert op.running_executor is None
        assert not runtime.calls
        runtime.signal(START)
        assert runtime.finished.wait(1)
        assert runtime.calls == ['tap', 'suffix']


@pytest.mark.parametrize('callback_pending', [False, True])
def test_only_active_tasks_veto_an_eligible_trigger(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, callback_pending: bool
) -> None:
    second_started, finish = Event(), Event()
    completed: Queue[Future[bool]] = Queue()
    now = 100.0

    def tap(press: bool, press_time: float | None, release: bool) -> None:
        if runtime.calls:
            second_started.set()
            assert finish.wait(2)
        runtime.attack(press, press_time, release)

    runtime.battle.normal_attack = tap
    op = runtime.load(BASIC)
    scene = op.trigger_2_scene[START]
    scene.interval_seconds = 0.5
    op.trigger_2_scene[INTERRUPT].priority = 0
    complete = op._on_task_done

    def observe(future: Future[bool]) -> None:
        if not callback_pending:
            complete(future)
        completed.put(future)

    monkeypatch.setattr(op, '_on_task_done', observe)
    monkeypatch.setattr(operator, 'time', SimpleNamespace(time=lambda: now))
    assert op.start_running_async()
    op._trigger_scene(START)
    first = completed.get(timeout=1)
    assert first.result()
    displayed = op.running_executor
    assert not displayed.running
    assert op.current_execution_info.trigger == START

    now = 100.49
    op._trigger_scene(START)
    assert op.running_executor is displayed
    assert runtime.calls == ['tap', 'suffix']

    now = 100.5
    try:
        op._trigger_scene(START)
        assert second_started.wait(1)
        active = op.running_executor
        assert active is not displayed
        if callback_pending:
            complete(first)
        assert op.running_executor_cnt.get() == 1
        now = 101.0
        op._trigger_scene(START)
        op._trigger_scene(INTERRUPT)
        assert op.running_executor is active
        assert op.last_trigger_time[id(scene)] == 100.5
    finally:
        finish.set()
    second = completed.get(timeout=1)
    if callback_pending:
        complete(second)
    assert second.result()
    assert runtime.calls == ['tap', 'suffix'] * 2
    assert op.running_executor_cnt.get() == 0


def test_resume_during_release_cannot_block_publication(runtime: Runtime) -> None:
    battle = runtime.battle
    battle.ctx.auto_battle_context = battle
    battle.start_context_async = battle.stop_context = lambda: None
    service = battle.state_record_service
    releasing, publish = Event(), Event()

    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.attack(press, press_time, release)
        if release:
            releasing.set()
            assert publish.wait(2)
            # Bound the same lock the service acquires, even on a regression.
            assert service.session_lock.acquire(timeout=0.25)
            try:
                service.update_state(StateRecord('按键-普通攻击-松开', time.time()))
            finally:
                service.session_lock.release()

    battle.normal_attack = attack
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 3}, SPECIAL))
    battle.resume_auto_battle()
    runtime.signal(SPECIAL)
    runtime.signal(START)
    assert runtime.held.wait(1)
    drained = Event()
    with op._task_lock:
        executor = op.running_executor
        with executor._op_lock:
            assert executor._worker is not None
            executor._worker.add_done_callback(lambda _: drained.set())
    clear = battle.clear_all_states

    def observe_reset() -> None:
        publish.set()
        clear()

    # Publish while resume holds the session lock if it starts resetting too soon.
    battle.clear_all_states = observe_reset
    with ThreadPoolExecutor(max_workers=2) as pool:
        stopped = pool.submit(battle.stop_auto_battle)
        try:
            assert releasing.wait(1)
            resumed = pool.submit(battle.resume_auto_battle)
            resumed.add_done_callback(lambda _: publish.set())
            stopped.result(timeout=1)
            resumed.result(timeout=1)
        finally:
            publish.set()
    assert not op.is_running
    assert op.running_executor_cnt.get() == 0
    assert runtime.calls == ['hold', 'release']
    assert drained.wait(1)
    battle.resume_auto_battle()
    runtime.signal(START)
    assert runtime.finished.wait(1)
    assert runtime.calls == ['hold', 'release', 'suffix']
