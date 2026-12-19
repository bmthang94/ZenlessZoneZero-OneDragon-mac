"""Intercept battle releases at the Mac mouse, below the controller's error handler."""

from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from queue import Queue
from typing import TYPE_CHECKING, Any

import pytest
import test_combo_guarded_input
import yaml
from test_combo_switch_confirmation import CHAIN, READY, frame
from test_combo_touch import BASIC, PROMPT, SPECIAL, Trace, draft, guarded
from test_combo_touch_cancel import Gate, paused_worker, prepare_mouse

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle.atomic_op.conditional_step import AtomicConditionalStep
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

if TYPE_CHECKING:
    from pathlib import Path


trace = test_combo_guarded_input.trace


def load(trace: Trace, root: Path, mode: str) -> AutoBattleOperator:
    hold: dict[str, Any] = {'op_name': BASIC, 'way': '按下', 'press': 0.01}
    steps = [hold]
    if mode == 'wrapped':
        action = guarded(hold)
        action['data'][0] = READY
        steps = [action]
    elif mode == 'split':
        steps = [
            {'op_name': f'{BASIC}-按下'},
            {'op_name': '等待秒数', 'seconds': 0.01},
            {'op_name': f'{BASIC}-松开'},
        ]
    data = draft(*steps, {'op_name': SPECIAL})
    data['scenes'][0].update(triggers=[CHAIN], priority=1, interval=0)
    data['scenes'].append(
        {
            'triggers': [PROMPT],
            'priority': 2,
            'interval': 0,
            'handlers': [
                {'states': f'[{PROMPT}]', 'operations': [{'op_name': SPECIAL}]}
            ],
        }
    )
    validate_touch_preset(data)
    folder = root / 'config/auto_battle'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'Hold.yml').write_text(yaml.safe_dump(data), encoding='utf-8')
    op = AutoBattleOperator(trace.battle, 'auto_battle', 'Hold')
    trace.battle.auto_op = op
    op.init()
    assert op.get_template_name() == 'Hold'
    assert op.start_running_async()
    frame(trace)
    return op


def mouse(
    trace: Trace, patch: pytest.MonkeyPatch, gate: Gate, error: Exception | None
) -> None:
    controller = trace.controller
    prepare_mouse(trace, patch, controller.TOUCH_NORMAL_ATTACK, gate, after_press=True)
    if error is not None:

        def fail(button: str) -> None:
            assert button == 'left'
            trace.events.append('failed up')
            raise error

        patch.setattr(controller._get_mac_virtual_hid_mouse(), 'release', fail)


@pytest.mark.parametrize('mode', ['wrapped', 'split', 'timed'])
@pytest.mark.parametrize('preempt', [False, True], ids=['completion', 'priority'])
@pytest.mark.parametrize('fail', [False, True], ids=['released', 'unknown'])
def test_release_controls_suffix_and_replacement(
    trace: Trace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    preempt: bool,
    fail: bool,
) -> None:
    op = load(trace, tmp_path, mode)
    gate = Gate()
    error = RuntimeError('HID release failed') if fail else None
    mouse(trace, monkeypatch, gate, error)
    results: Queue[Future[bool]] = Queue()
    complete = op._on_task_done

    def done(future: Future[bool]) -> None:
        complete(future)
        results.put(future)

    monkeypatch.setattr(op, '_on_task_done', done)
    op._trigger_scene(CHAIN)
    run = op.running_executor
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            worker = paused_worker(run, gate)
            if preempt:
                current = run._current_op
                cancelled = (
                    current._cancelled
                    if isinstance(current, AtomicConditionalStep)
                    else current._dispatch.cancelled
                )
                op.state_record_service._update_state_recorder(
                    StateRecord(PROMPT, time.time())
                )
                interrupt = pool.submit(op._trigger_scene, PROMPT)
                assert cancelled.wait(2)
        finally:
            gate.resume.set()
        if preempt:
            assert interrupt.exception(timeout=2) is error
            worker.result(timeout=2)
    first = results.get(timeout=2)
    if fail:
        if not preempt:
            assert first.exception() is error
        assert not op.is_running
        assert op.running_executor is None
        assert trace.events == ['down basic', 'failed up']
        op.stop_running()
        assert trace.events.count('failed up') == 1
    else:
        if preempt:
            assert sorted([first.result(), results.get(timeout=2).result()]) == [
                False,
                True,
            ]
            assert op.current_execution_info.trigger == PROMPT
        else:
            assert first.result()
        assert op.is_running
        assert trace.events == ['down basic', 'up', 'click special_attack']


@pytest.mark.parametrize('mode', ['split', 'timed'])
def test_preemption_before_failed_release_future_is_published(
    trace: Trace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    op = load(trace, tmp_path, mode)
    sent, publish = Gate(), Gate()
    sent.resume.set()
    error = OSError('lost release acknowledgement')
    mouse(trace, monkeypatch, sent, error)
    original = Future.set_exception

    def pause(future: Future[Any], exc: BaseException) -> None:
        if exc is error and not publish.entered.is_set():
            publish.pause()
        original(future, exc)

    monkeypatch.setattr(Future, 'set_exception', pause)
    op._trigger_scene(CHAIN)
    try:
        worker = paused_worker(op.running_executor, publish)
        op.state_record_service._update_state_recorder(StateRecord(PROMPT, time.time()))
        with pytest.raises(OSError, match='lost release acknowledgement'):
            op._trigger_scene(PROMPT)
        assert not op.is_running
    finally:
        publish.resume.set()
    assert worker.exception(timeout=2) is error
    assert trace.events == ['down basic', 'failed up']


def test_unowned_touch_retains_best_effort_cleanup(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = Gate()
    gate.resume.set()
    mouse(trace, monkeypatch, gate, TimeoutError('device unavailable'))
    assert trace.controller.touch_down(trace.controller.TOUCH_NORMAL_ATTACK)
    trace.controller.touch_up()
    trace.controller.touch_up()
    assert trace.events == ['down basic', 'failed up']
