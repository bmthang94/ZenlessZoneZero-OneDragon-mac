"""Intercept native guarded inputs after mouse preparation and before HID delivery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from test_combo_touch import (
    ASSIST,
    BASIC,
    NEXT,
    PREVIOUS,
    PROMPT,
    SPECIAL,
    SWITCH,
    TEAM,
    Trace,
    guarded,
)
from test_combo_touch_cancel import REAL_TAP, TARGET, Gate, paused_worker, prepare_mouse

from one_dragon.base.controller import pc_controller_base
from one_dragon.base.controller.pc_controller_base import PcControllerBase
from one_dragon.utils import os_utils
from zzz_od.auto_battle.atomic_op.btn_common import AtomicBtnCommon
from zzz_od.auto_battle.atomic_op.btn_quick_assist import AtomicBtnQuickAssist
from zzz_od.auto_battle.atomic_op.btn_switch_agent import AtomicBtnSwitchAgent
from zzz_od.auto_battle.atomic_op.conditional_step import AtomicConditionalStep
from zzz_od.auto_battle.auto_battle_agent_context import TeamInfo
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.controller.button_dispatch import check_dispatch

if TYPE_CHECKING:
    from collections.abc import Iterator
    from concurrent.futures import Future

    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_def import OperationDef

REAL_PRESS = PcControllerBase.btn_press
START = '自定义-Start'
INTERRUPT = '自定义-Interrupt'


@pytest.fixture
def trace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Trace]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    trace = Trace(monkeypatch)
    try:
        yield trace
    finally:
        if trace.battle.auto_op is not None:
            trace.battle.auto_op.dispose()
        if trace.controller._touch_held:
            trace.controller.touch_up()


def load(trace: Trace, *actions: dict[str, Any]) -> AutoBattleOperator:
    preset = {
        'team_list': [TEAM],
        'auto_turn_interval': 0,
        'auto_lock_interval': 0,
        'fallback_attack_enabled': False,
        'scenes': [
            {
                'triggers': [START],
                'interval': 0,
                'priority': 1,
                'handlers': [{'operations': [*actions, {'op_name': SPECIAL}]}],
            },
            {
                'triggers': [INTERRUPT],
                'interval': 0,
                'priority': 2,
                'handlers': [{'operations': [{'op_name': '按键-连携技-左'}]}],
            },
        ],
    }
    folder = Path(os_utils.get_work_dir()) / 'config/auto_battle'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'Test.yml').write_text(yaml.safe_dump(preset), encoding='utf-8')
    op = AutoBattleOperator(trace.battle, 'auto_battle', 'Test')
    trace.battle.auto_op = op
    op.init()
    assert op.get_template_name() == 'Test'
    assert op.start_running_async()
    return op


def start(trace: Trace, op: AutoBattleOperator) -> None:
    trace.battle.agent_context.team_info = TeamInfo(TEAM)
    trace.observe(TARGET)
    trace.observe(PROMPT)
    op._trigger_scene(START)


@pytest.mark.parametrize('preempt', [False, True], ids=['stop', 'priority'])
@pytest.mark.parametrize(
    'name, route, child, hold, sent',
    [
        (BASIC, 'basic', AtomicBtnCommon, False, False),
        (SPECIAL, 'special_attack', AtomicBtnCommon, False, False),
        (NEXT, 'switch_next', AtomicBtnCommon, False, False),
        (ASSIST, 'switch_next', AtomicBtnQuickAssist, False, False),
        (SWITCH, 'switch_next', AtomicBtnSwitchAgent, False, False),
        (BASIC, 'basic', AtomicBtnCommon, True, False),
        (SPECIAL, 'special_attack', AtomicBtnCommon, True, False),
        (BASIC, 'basic', AtomicBtnCommon, True, True),
        (SPECIAL, 'special_attack', AtomicBtnCommon, True, True),
    ],
)
def test_cancel_guard_during_mouse_preparation(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    preempt: bool,
    name: str,
    route: str,
    child: type[AtomicOp],
    hold: bool,
    sent: bool,
) -> None:
    action: dict[str, Any] = {'op_name': name}
    if hold:
        action.update(way='按下', press=0.02)
    if name == SWITCH:
        action['agent_name'] = TEAM[1]
    op = load(trace, guarded(action))
    gate = Gate()
    controller = trace.controller
    target = (
        controller.TOUCH_NORMAL_ATTACK
        if name == BASIC
        else controller.TOUCH_BUTTON_POS[route]
    )
    prepare_mouse(trace, monkeypatch, target, gate, after_press=sent)
    factory = trace.battle.atomic_op_factory
    create = factory.get_atomic_op
    children: list[AtomicOp] = []

    def record_child(operation: OperationDef) -> AtomicOp:
        instance = create(operation)
        children.append(instance)
        return instance

    monkeypatch.setattr(factory, 'get_atomic_op', record_child)
    complete = op._on_task_done
    results: Queue[Future[bool]] = Queue()

    def finish(future: Future[bool]) -> None:
        complete(future)
        results.put(future)

    monkeypatch.setattr(op, '_on_task_done', finish)
    start(trace, op)
    run = op.running_executor
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            worker = paused_worker(run, gate)
            wrapper = run._current_op
            assert isinstance(wrapper, AtomicConditionalStep)
            assert len(children) == 1 and type(children[0]) is child
            assert trace.events == ([f'down {route}'] if sent else [])
            stopping = (
                pool.submit(op._trigger_scene, INTERRUPT)
                if preempt
                else pool.submit(op.stop_running)
            )
            assert wrapper._cancelled.wait(2)
        finally:
            gate.resume.set()
        stopping.result(timeout=2)
        worker.result(timeout=2)
    expected = [f'down {route}', 'up'] if sent else []
    if preempt:
        assert sorted(results.get(timeout=2).result() for _ in range(2)) == [
            False,
            True,
        ]
        assert op.current_execution_info.trigger == INTERRUPT
        expected.append('key q')
    else:
        assert not results.get(timeout=2).result()
    assert trace.events == expected
    assert not controller._touch_held
    assert controller._touch_owner is None

    trace.events.clear()
    if not preempt:
        assert op.start_running_async()
    start(trace, op)
    assert results.get(timeout=2).result()
    assert len(children) == 2 and children[0] is not children[1]
    healthy = [f'down {route}', 'up'] if hold else [f'click {route}']
    assert trace.events == [*healthy, 'click special_attack']
    assert not controller._touch_held


def test_cancel_guard_before_blocking_cleanup_of_an_earlier_hold(
    trace: Trace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first Down owns the touch. A second hold on the same button cannot claim it.
    op = load(
        trace,
        {'op_name': f'{BASIC}-按下'},
        guarded({'op_name': BASIC, 'way': '按下', 'press': 5}),
    )
    attempted, cleanup = Gate(), Gate()
    attack = trace.controller.normal_attack
    first = None

    def intercept(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        nonlocal first
        dispatch = check_dispatch()
        if release and dispatch is first:
            cleanup.pause()
        attack(press, press_time, release)
        if press:
            if first is None:
                first = dispatch
            else:
                attempted.pause()

    monkeypatch.setattr(trace.controller, 'normal_attack', intercept)
    start(trace, op)
    run = op.running_executor
    old = op._task_future
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            worker = paused_worker(run, attempted)
            wrapper = run._current_op
            stopped = pool.submit(op.stop_running)
            assert wrapper._cancelled.wait(2)
            attempted.resume.set()
            assert cleanup.entered.wait(2)
            assert not stopped.done()
            assert trace.controller._touch_dispatch is first
            assert trace.events == ['down basic']
        finally:
            attempted.resume.set()
            cleanup.resume.set()
        stopped.result(timeout=2)
        worker.result(timeout=2)
    assert not old.result(timeout=2)
    assert trace.events == ['down basic', 'up']
    assert not trace.controller._touch_held


@pytest.mark.parametrize(
    'action, sent',
    [
        ({'op_name': PREVIOUS}, None),
        ({'op_name': SWITCH, 'agent_name': TEAM[2]}, None),
        ({'op_name': BASIC, 'way': '按下', 'press': 1}, None),
        ({'op_name': SPECIAL, 'way': '按下', 'press': 1}, None),
        ({'op_name': BASIC, 'way': '按下', 'press': 1}, 'mouse_left'),
        ({'op_name': SPECIAL, 'way': '按下', 'press': 1}, 'e'),
    ],
)
def test_cancel_guard_on_keyboard_route(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    action: dict[str, Any],
    sent: str | None,
) -> None:
    op = load(trace, guarded(action))
    controller = trace.controller
    controller.touch_ui_enabled = False
    gate = Gate()

    def press(key: str) -> None:
        trace.events.append(f'down {key}')
        if sent:
            gate.pause()

    def device() -> SimpleNamespace:
        if not sent:
            gate.pause()
        return SimpleNamespace(
            key_tap=lambda code, duration: trace.events.append('keyboard tap'),
            key_down=lambda code: press('e'),
            press=lambda button: press(f'mouse_{button}'),
        )

    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(PcControllerBase, 'btn_tap', REAL_TAP)
    monkeypatch.setattr(PcControllerBase, 'btn_press', REAL_PRESS)
    monkeypatch.setattr(controller, 'game_win', SimpleNamespace(is_win_active=True))
    monkeypatch.setattr(controller, '_get_mac_virtual_hid_mouse', device)
    start(trace, op)
    run = op.running_executor
    old = op._task_future
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            worker = paused_worker(run, gate)
            previous = list(trace.events)
            if sent:
                assert previous == [f'down {sent}']
            else:
                assert all(event.startswith('release ') for event in previous)
            wrapper = run._current_op
            stopping = pool.submit(op.stop_running)
            assert wrapper._cancelled.wait(2)
        finally:
            gate.resume.set()
        stopping.result(timeout=2)
        worker.result(timeout=2)
    assert not old.result(timeout=2)
    assert trace.events == (previous + [f'release {sent}'] if sent else previous)
