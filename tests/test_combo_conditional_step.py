"""Drive real guarded steps and native preemption without a game or controller."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import yaml

from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.auto_battle.atomic_op import conditional_step
from zzz_od.auto_battle.atomic_op.conditional_step import (
    MAX_WAIT_SECONDS,
    AtomicConditionalStep,
    parse_conditional_step,
)
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

if TYPE_CHECKING:
    from collections.abc import Iterator

    from one_dragon.base.conditional_operation.state_recorder import StateRecorder
    from zzz_od.context.zzz_context import ZContext

PROMPT = '按键可用-快速支援'
SPECIAL = '按键可用-特殊攻击'
ULTIMATE = '按键可用-终结技'
TEAM = ['蕾米埃尔', '维琳娜']
BASIC = {'op_name': '按键-普通攻击', 'post_delay': 0.1}
ASSIST = {'op_name': '按键-快速支援', 'post_delay': 0.1}
SUFFIX = {'op_name': '按键-特殊攻击'}
START = '自定义-Start'
INTERRUPT = '自定义-Interrupt'


def guard(
    action: dict[str, Any] = ASSIST,
    state: str = PROMPT,
    timeout: str = '0',
) -> dict[str, Any]:
    return {
        'op_name': 'conditional_step',
        'data': [
            state,
            'skip' if timeout == '0' else 'wait',
            timeout,
            json.dumps(action),
        ],
    }


class Runtime:
    def __init__(self, root: Path) -> None:
        self.folder: Path = root / 'config/auto_battle'
        self.folder.mkdir(parents=True)
        self.battle: AutoBattleContext = AutoBattleContext(
            cast('ZContext', SimpleNamespace())
        )
        self.calls: list[str] = []
        self.held: Event = Event()
        self.released: Event = Event()
        self.finished: Event = Event()
        self.battle.quick_assist = lambda: self.calls.append('assist')
        self.battle.normal_attack = self.attack
        self.battle.special_attack = self.suffix
        self.battle.switch_by_name = self.calls.append
        self.battle.switch_next = lambda **_: self.calls.append('next')
        self.battle.switch_prev = lambda **_: self.calls.append('previous')

    def attack(
        self,
        press: bool = False,
        press_time: float | None = None,
        release: bool = False,
    ) -> None:
        if release:
            self.calls.append('release')
            self.released.set()
        elif press:
            self.calls.append('hold')
            self.held.set()
        else:
            self.calls.append('tap')

    def suffix(self, press: bool, press_time: float | None, release: bool) -> None:
        self.calls.append('suffix')
        self.finished.set()

    def signal(self, state: str = PROMPT, timestamp: float | None = None) -> None:
        self.battle.state_record_service.update_state(
            StateRecord(state, time.time() if timestamp is None else timestamp)
        )

    def load(self, *steps: dict[str, Any]) -> AutoBattleOperator:
        data = {
            'team_list': [TEAM],
            'auto_turn_interval': 0,
            'auto_lock_interval': 0,
            'fallback_attack_enabled': False,
            'scenes': [
                {
                    'triggers': [START],
                    'interval': 0,
                    'priority': 1,
                    'handlers': [{'operations': [*steps, SUFFIX]}],
                },
                {
                    'triggers': [INTERRUPT],
                    'interval': 0,
                    'priority': 2,
                    'handlers': [{'operations': [ASSIST]}],
                },
            ],
        }
        (self.folder / 'Test.yml').write_text(yaml.safe_dump(data), encoding='utf-8')
        op = AutoBattleOperator(self.battle, 'auto_battle', 'Test')
        self.battle.auto_op = op
        op.init()
        assert op.get_template_name() == 'Test'
        return op


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Runtime]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    runtime = Runtime(tmp_path)
    yield runtime
    if runtime.battle.auto_op is not None:
        runtime.battle.auto_op.dispose()


def executor(op: AutoBattleOperator) -> OperationExecutor:
    now = time.time()
    match = op.trigger_2_scene[START].match_execution(now)
    assert match
    return OperationExecutor(match.op_list, now)


@pytest.mark.parametrize(
    'age,expected',
    [(None, []), (0, ['assist']), (1, ['assist']), (1.01, []), (-0.01, [])],
)
def test_only_fresh_detections(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    age: float | None,
    expected: list[str],
) -> None:
    now = 1800000000.0
    monkeypatch.setattr(
        conditional_step,
        'time',
        SimpleNamespace(time=lambda: now, monotonic=time.monotonic),
    )
    op = runtime.load(guard())
    assert PROMPT in op.usage_states
    if age is not None:
        runtime.signal(PROMPT, now - age)
    assert executor(op).run_async().result(timeout=2)
    assert runtime.calls == [*expected, 'suffix']


@pytest.mark.parametrize('becomes_ready', [True, False])
def test_previous_input_changes_guard_after_match(
    runtime: Runtime, becomes_ready: bool
) -> None:
    def previous(press: bool, press_time: float | None, release: bool) -> None:
        runtime.calls.append('first')
        if becomes_ready:
            runtime.signal()
        else:
            runtime.battle.state_record_service.update_state(
                StateRecord(PROMPT, is_clear=True)
            )

    runtime.battle.normal_attack = previous
    op = runtime.load(BASIC, guard())
    if not becomes_ready:
        runtime.signal()
    assert executor(op).run_async().result(timeout=2)
    assert runtime.calls == (
        ['first', 'assist', 'suffix'] if becomes_ready else ['first', 'suffix']
    )


@pytest.mark.parametrize('success', [False, True])
def test_wait_or_skip_only_one_step(
    runtime: Runtime, success: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = runtime.load(guard(timeout='2' if success else '0.06'))
    checked = observe_check(monkeypatch)
    start = time.monotonic()
    future = executor(op).run_async()
    assert checked.wait(1)
    if success:
        runtime.signal()
    assert future.result(timeout=1)
    if not success:
        assert time.monotonic() - start >= 0.055
        runtime.signal()
    assert runtime.calls == (['assist', 'suffix'] if success else ['suffix'])


def observe_check(monkeypatch: pytest.MonkeyPatch) -> Event:
    first_check = Event()
    original = AtomicConditionalStep._ready

    def observe(step: AtomicConditionalStep) -> bool:
        result = original(step)
        first_check.set()
        return result

    monkeypatch.setattr(AtomicConditionalStep, '_ready', observe)
    return first_check


def test_stop_before_execute_does_not_cancel_rematch(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = runtime.load(guard())
    runtime.signal()
    queued, resume, returned = Event(), Event(), Event()
    execute = AtomicConditionalStep.execute

    def delayed(step: AtomicConditionalStep) -> None:
        queued.set()
        resume.wait(2)
        execute(step)
        returned.set()

    monkeypatch.setattr(AtomicConditionalStep, 'execute', delayed)
    old = executor(op)
    future = old.run_async()
    try:
        assert queued.wait(1)
        assert not old.stop()
        assert not future.result(timeout=1)
        monkeypatch.setattr(AtomicConditionalStep, 'execute', execute)
        assert executor(op).run_async().result(timeout=1)
    finally:
        resume.set()
    assert returned.wait(1)
    assert runtime.calls == ['assist', 'suffix']


@pytest.mark.parametrize('hold', [True, False])
def test_higher_priority_scene_drops_old_suffix(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, hold: bool
) -> None:
    checked = observe_check(monkeypatch)
    step = (
        guard({**BASIC, 'way': '按下', 'press': 5}, SPECIAL)
        if hold
        else guard(timeout='5')
    )
    op = runtime.load(step)
    assert op.start_running_async()
    if hold:
        runtime.signal(SPECIAL)
    op._trigger_scene(START)
    assert (runtime.held if hold else checked).wait(1)
    op._trigger_scene(INTERRUPT)
    runtime.signal()
    if hold:
        assert runtime.released.wait(1)
    assert not runtime.finished.wait(0.15)
    assert runtime.calls == (['hold', 'release', 'assist'] if hold else ['assist'])


def test_resume_before_and_after_reset(runtime: Runtime) -> None:
    op = runtime.load(guard())
    assert op.start_running_async()
    runtime.signal()
    op.stop_running()

    # Exercise the actual order on resume without starting the audio recorder.
    def before_reset() -> None:
        assert executor(op).run_async().result(timeout=1)

    runtime.battle.start_context_async = before_reset
    runtime.battle.resume_auto_battle()
    assert runtime.calls == ['suffix']
    assert (
        runtime.battle.state_record_service.get_state_recorder(PROMPT).last_record_time
        == -1
    )
    runtime.finished.clear()
    runtime.signal()
    op._trigger_scene(START)
    assert runtime.finished.wait(1)
    assert runtime.calls == ['suffix', 'assist', 'suffix']


@pytest.mark.parametrize(
    'action,expected',
    [
        (BASIC, ['tap']),
        ({**BASIC, 'way': '按下', 'press': 0.03}, ['hold', 'release']),
        ({'op_name': '等待秒数', 'seconds': 0.02}, []),
        (
            {'op_name': '按键-切换角色', 'agent_name': TEAM[1], 'post_delay': 0.1},
            [TEAM[1]],
        ),
        ({'op_name': '按键-切换角色-下一个', 'post_delay': 0.1}, ['next']),
        ({'op_name': '按键-切换角色-上一个', 'post_delay': 0.1}, ['previous']),
    ],
)
def test_allowed_native_dispatch(
    runtime: Runtime, action: dict[str, Any], expected: list[str]
) -> None:
    op = runtime.load(guard(action, ULTIMATE))
    runtime.signal(ULTIMATE)
    start = time.monotonic()
    assert executor(op).run_async().result(timeout=2)
    assert (
        time.monotonic() - start
        >= action.get('post_delay', action.get('seconds'))
        + action.get('press', 0)
        - 0.005
    )
    assert runtime.calls == [*expected, 'suffix']


def test_invalid_switch_rejected_by_operator(runtime: Runtime) -> None:
    with pytest.raises(ValueError, match='target'):
        runtime.load(
            guard(
                {'op_name': '按键-切换角色', 'agent_name': '菲欧妮', 'post_delay': 0.1}
            )
        )


def test_template_cannot_replace_guard_before_validation(runtime: Runtime) -> None:
    templates = runtime.folder.parent / 'auto_battle_operation'
    templates.mkdir()
    (templates / 'Other.yml').write_text(
        yaml.safe_dump({'operations': [BASIC]}), encoding='utf-8'
    )
    with pytest.raises(ValueError, match='operation_template'):
        runtime.load({**guard(), 'operation_template': 'Other'})


def test_legacy_operations_reuse_instances_in_order(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = runtime.load(BASIC, ASSIST)
    first, second = executor(op), executor(op)
    assert PROMPT not in op.usage_states
    assert first.op_list is second.op_list
    seen = []
    first_action = first.op_list[0]
    execute = first_action.execute

    def record_identity() -> None:
        seen.append(True)
        execute()

    monkeypatch.setattr(first_action, 'execute', record_identity)
    for run in (first, second):
        assert run.run_async().result(timeout=2)
    assert len(seen) == 2
    assert runtime.calls == ['tap', 'assist', 'suffix'] * 2


@pytest.mark.parametrize(
    'bad',
    [
        {**guard(), 'repeat': 1},
        {'op_name': 'conditional_step', 'data': [PROMPT, 'skip', 0, '{}']},
        guard(state='自定义-Fake'),
        guard(state=SPECIAL),
        guard(timeout='nan'),
        guard(timeout='inf'),
        guard(timeout='5.01'),
        guard(timeout='-1'),
        guard(timeout='0.0'),
        guard(guard()),
        guard({**BASIC, 'repeat': 1}),
        guard({**BASIC, 'post_delay': 0}),
        guard({**BASIC, 'way': '松开'}),
        guard({**BASIC, 'way': '按下'}),
        guard({**BASIC, 'way': '按下', 'press': float('inf')}),
        guard({**BASIC, 'way': '按下', 'press': True}),
        guard({'operation_template': 'Other'}),
        guard({'op_name': '等待秒数', 'seconds': -1}),
        guard({'op_name': '等待秒数', 'seconds': float('nan')}),
        guard({'op_name': '按键-普通攻击-按下', 'post_delay': 0.1}),
        guard({'op_name': '按键-切换角色', 'agent_name': '菲欧妮', 'post_delay': 0.1}),
    ],
)
def test_invalid_wrappers_fail_closed(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_conditional_step(bad, TEAM)


def test_timeout_cap_and_strict_json() -> None:
    assert MAX_WAIT_SECONDS == 5.0
    assert parse_conditional_step(guard(timeout='5'), TEAM).timeout == MAX_WAIT_SECONDS
    data = guard()
    data['data'][-1] = (
        '{"op_name":"unknown","op_name":"按键-快速支援","post_delay":0.1}'
    )
    with pytest.raises(ValueError, match='duplicate'):
        parse_conditional_step(data, TEAM)


def test_fixed_wait_interrupts_without_suffix(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = runtime.load(guard({'op_name': '等待秒数', 'seconds': 5}, timeout='0.05'))
    runtime.signal()
    entered, exited = Event(), Event()

    class ObservedEvent(Event):
        def wait(self, timeout: float | None = None) -> bool:
            if timeout != 5:
                return super().wait(timeout)
            entered.set()
            result = super().wait(timeout)
            exited.set()
            return result

    monkeypatch.setattr(conditional_step, 'Event', ObservedEvent)
    active = executor(op)
    future = active.run_async()
    assert entered.wait(1)
    assert not exited.wait(0.075)
    assert not active.stop()
    assert exited.wait(1)
    assert not future.result(timeout=1)
    assert not runtime.calls


def test_stopping_pending_wait_cannot_revive_old_action(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = observe_check(monkeypatch)
    op = runtime.load(guard(timeout='5'))
    assert op.start_running_async()
    op._trigger_scene(START)
    assert checked.wait(1)
    drained = Event()
    op.running_executor._worker.add_done_callback(lambda _: drained.set())
    op.stop_running()
    assert drained.wait(1)
    runtime.signal()
    checked.clear()
    assert op.start_running_async()
    op._trigger_scene(START)
    assert checked.wait(1)
    assert not runtime.finished.wait(0.15)
    assert not runtime.calls
    runtime.signal()
    assert runtime.finished.wait(1)
    assert runtime.calls == ['assist', 'suffix']


@pytest.mark.parametrize('action', [ASSIST, {'op_name': '等待秒数', 'seconds': 0.01}])
def test_transient_signal_can_recover_before_deadline(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, action: dict[str, Any]
) -> None:
    op = runtime.load(guard(action, timeout='2'))
    runtime.signal()
    lost = Event()
    dispatch = AtomicConditionalStep._dispatch

    def clear_first(step: AtomicConditionalStep, deadline: float) -> bool:
        if not lost.is_set():
            runtime.battle.state_record_service.update_state(
                StateRecord(PROMPT, is_clear=True)
            )
            result = dispatch(step, deadline)
            lost.set()
            return result
        return dispatch(step, deadline)

    monkeypatch.setattr(AtomicConditionalStep, '_dispatch', clear_first)
    future = executor(op).run_async()
    assert lost.wait(1)
    assert not runtime.finished.wait(0.05)
    runtime.signal()
    assert future.result(timeout=1)
    assert runtime.calls == (['assist', 'suffix'] if action == ASSIST else ['suffix'])


@pytest.mark.parametrize('slow_lookup', [1, 2])
def test_fixed_wait_skips_if_lookup_overruns_deadline(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, slow_lookup: int
) -> None:
    op = runtime.load(guard({'op_name': '等待秒数', 'seconds': 0.15}, timeout='0.02'))
    runtime.signal()
    service = runtime.battle.state_record_service
    lookup = service.get_state_recorder
    checks = 0
    waits: list[float | None] = []

    def delayed_lookup(name: str) -> StateRecorder | None:
        nonlocal checks
        if name == PROMPT:
            checks += 1
            if checks == slow_lookup:
                time.sleep(0.04)
        return lookup(name)

    class ObservedEvent(Event):
        def wait(self, timeout: float | None = None) -> bool:
            waits.append(timeout)
            return super().wait(timeout)

    monkeypatch.setattr(service, 'get_state_recorder', delayed_lookup)
    monkeypatch.setattr(conditional_step, 'Event', ObservedEvent)
    assert executor(op).run_async().result(timeout=2)
    assert checks >= slow_lookup
    assert 0.15 not in waits
    assert runtime.calls == ['suffix']


def test_fixed_wait_can_finish_after_guard_deadline(runtime: Runtime) -> None:
    op = runtime.load(guard({'op_name': '等待秒数', 'seconds': 0.12}, timeout='0.05'))
    runtime.signal()
    start = time.monotonic()
    assert executor(op).run_async().result(timeout=2)
    assert time.monotonic() - start >= 0.115
    assert runtime.calls == ['suffix']


@pytest.mark.parametrize('failing_input', ['press', 'release'])
def test_failed_press_or_release_is_visible_and_never_retried(
    runtime: Runtime, failing_input: str
) -> None:
    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.attack(press, press_time, release)
        if (press and failing_input == 'press') or (
            release and failing_input == 'release'
        ):
            raise RuntimeError(f'{failing_input} failed')

    runtime.battle.normal_attack = attack
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 0.02}, SPECIAL))
    runtime.signal(SPECIAL)
    step = cast(AtomicConditionalStep, executor(op).op_list[0]).for_execution()
    with pytest.raises(RuntimeError, match=f'{failing_input} failed'):
        step.execute()
    assert runtime.calls == ['hold', 'release']
    runtime.battle.normal_attack = runtime.attack
    assert executor(op).run_async().result(timeout=1)
    assert runtime.calls == ['hold', 'release', 'hold', 'release', 'suffix']


def test_stop_owns_release_error_even_when_worker_wakes_first(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.attack(press, press_time, release)
        if release:
            raise RuntimeError('release failed')

    runtime.battle.normal_attack = attack
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 5}, SPECIAL))
    runtime.signal(SPECIAL)
    step = cast(AtomicConditionalStep, executor(op).op_list[0]).for_execution()
    wake = step._cancelled.set
    worker_finished = Event()

    def wake_worker_first() -> None:
        wake()
        worker_finished.wait(timeout=1)

    def worker() -> None:
        try:
            step.execute()
        finally:
            worker_finished.set()

    monkeypatch.setattr(step._cancelled, 'set', wake_worker_first)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        assert runtime.held.wait(1)
        with pytest.raises(RuntimeError, match='release failed'):
            step.stop()
        future.result(timeout=1)
    step.stop()
    assert runtime.calls == ['hold', 'release']
    runtime.battle.normal_attack = runtime.attack
    runtime.battle.state_record_service.update_state(
        StateRecord(SPECIAL, is_clear=True)
    )
    assert executor(op).run_async().result(timeout=1)
    assert runtime.calls == ['hold', 'release', 'suffix']


def test_stop_sees_failure_of_release_already_in_progress(runtime: Runtime) -> None:
    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        runtime.attack(press, press_time, release)
        if release:
            assert step._cancelled.wait(1)
            raise RuntimeError('automatic release failed')

    runtime.battle.normal_attack = attack
    op = runtime.load(guard({**BASIC, 'way': '按下', 'press': 0.01}, SPECIAL))
    runtime.signal(SPECIAL)
    step = cast(AtomicConditionalStep, executor(op).op_list[0]).for_execution()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(step.execute)
        assert runtime.released.wait(1)
        with pytest.raises(RuntimeError, match='automatic release failed'):
            step.stop()
        with pytest.raises(RuntimeError, match='automatic release failed'):
            future.result(timeout=1)
    step.stop()
    assert runtime.calls == ['hold', 'release']
