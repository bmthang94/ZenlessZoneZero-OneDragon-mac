"""Replay split attack cancellation through real scene matching and touch routing."""

from __future__ import annotations

import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from test_combo_touch import BASIC, PRESET, PROMPT, SPECIAL, TEAM, Trace

from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.controller import pc_controller_base
from one_dragon.base.controller.pc_controller_base import PcControllerBase
from one_dragon.base.geometry.point import Point
from one_dragon.utils import os_utils
from zzz_od.auto_battle.atomic_op import wait
from zzz_od.auto_battle.auto_battle_agent_context import TeamInfo
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.controller import zzz_pc_controller
from zzz_od.controller.button_dispatch import ButtonDispatch

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from concurrent.futures import Future

    from zzz_od.auto_battle.atomic_op.btn_common import AtomicSplitAttack

STAGE = '自定义-开场-维琳娜'
TARGET = '快速支援-菲欧妮'
OPENER = [
    'down basic',
    'up',
    'down special_attack',
    'up',
    'click switch_next',
    'click switch_next',
]


class Gate:
    def __init__(self) -> None:
        self.entered: Event = Event()
        self.resume: Event = Event()

    def pause(self, timeout: float | None = None) -> None:
        self.entered.set()
        assert self.resume.wait(6)


class FastWait(Event):
    """Keep the native waiter and skip only the elapsed time in unpaused waits."""

    def wait(self, timeout: float | None = None) -> bool:
        return self.is_set()


@pytest.fixture(params=['sample', 'merged'])
def runtime(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Trace, AutoBattleOperator]]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    monkeypatch.setattr(wait, 'threading', SimpleNamespace(Event=FastWait))
    source = Path(__file__).resolve().parents[1] / 'config/auto_battle'
    folder = tmp_path / 'config/auto_battle'
    folder.mkdir(parents=True)
    name = f'{PRESET}.{request.param}.yml'
    shutil.copyfile(source / name, folder / name)
    trace = Trace(monkeypatch)
    op = AutoBattleOperator(
        trace.battle, 'auto_battle', PRESET, read_from_merged=request.param == 'merged'
    )
    trace.battle.auto_op = op
    op.init()
    try:
        assert op.get_template_name() == PRESET
        trace.observe('前台-蕾米埃尔')
        yield trace, op
    finally:
        op.dispose()
        if trace.controller._touch_held:
            trace.controller.touch_up()


def paused_worker(run: OperationExecutor, gate: Gate) -> Future[None]:
    assert gate.entered.wait(2)
    with run._op_lock:
        assert run._worker is not None
        return run._worker


def pause_attack(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    action: AtomicSplitAttack,
    attribute: str,
    boundary: str,
    gate: Gate,
) -> None:
    if boundary in ('queued', 'queued_release'):
        cls = type(action)
        execute = cls.execute

        def queued(button: AtomicSplitAttack) -> None:
            selected = button.release if boundary == 'queued_release' else button.press
            if selected and not gate.entered.is_set():
                gate.pause()
            execute(button)

        monkeypatch.setattr(cls, 'execute', queued)
        return

    attack = getattr(trace.controller, attribute)
    downs = 0

    def intercept(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        nonlocal downs
        downs += int(press)
        if not gate.entered.is_set() and (
            (release and boundary == 'release')
            or (press and boundary == 'first')
            or (press and boundary == 'repeat' and downs == 2)
        ):
            gate.pause()
        attack(press, press_time, release)

    monkeypatch.setattr(trace.controller, attribute, intercept)


@pytest.mark.parametrize(
    'attribute, start', [('normal_attack', 0), ('special_attack', 9)]
)
@pytest.mark.parametrize(
    'boundary', ['queued', 'first', 'repeat', 'queued_release', 'release']
)
@pytest.mark.parametrize('preempt', [False, True], ids=['stop', 'priority'])
def test_split_attack_interruption(
    runtime: tuple[Trace, AutoBattleOperator],
    monkeypatch: pytest.MonkeyPatch,
    attribute: str,
    start: int,
    boundary: str,
    preempt: bool,
) -> None:
    trace, op = runtime
    info = op.normal_scene.match_execution(time.time())
    assert info is not None
    info.priority = op.normal_scene.priority
    gate, fresh_hold = Gate(), Gate()
    pause_attack(trace, monkeypatch, info.op_list[start], attribute, boundary, gate)
    finished: Queue[Future[bool]] = Queue()
    complete = op._on_task_done

    def done(future: Future[bool]) -> None:
        complete(future)
        finished.put(future)

    monkeypatch.setattr(op, '_on_task_done', done)
    op._input_token = op._input_admission.start()
    assert op._input_token is not None
    op.is_running = True
    with op._task_lock:
        old = op._start_task(info, id(op.normal_scene), time.time())
    old.add_done_callback(done)
    try:
        worker = paused_worker(op.running_executor, gate)
        if preempt:
            op.state_record_service.batch_update_states(
                [StateRecord(TARGET, time.time()), StateRecord(PROMPT, time.time())]
            )
            assert sorted(finished.get(timeout=2).result() for _ in range(2)) == [
                False,
                True,
            ]
            assert op.current_execution_info.trigger == PROMPT
        op.stop_running()
        assert not old.result(timeout=2)
        assert not trace.controller._touch_held
        expected = OPENER[:2] if start else []
        if boundary in ('repeat', 'queued_release', 'release'):
            expected += OPENER[2:4] if start else OPENER[:2]
        if preempt:
            expected.append('click switch_next')
        assert trace.events == expected
        assert op.state_record_service.get_state_recorder(STAGE).last_record_time < 1

        trace.battle.agent_context.team_info = TeamInfo(TEAM)
        trace.observe('前台-蕾米埃尔')
        fresh = op.normal_scene.match_execution(time.time())
        assert fresh is not None
        monkeypatch.setattr(
            fresh.op_list[start + 1]._stop_event, 'wait', fresh_hold.pause
        )
        trace.events.clear()
        if boundary not in ('release', 'queued_release'):
            gate.resume.set()
            worker.result(timeout=2)
            assert trace.events == []
            assert not trace.controller._touch_held
            trace.run({'op_name': BASIC if start else SPECIAL})
            assert trace.events == ['click basic' if start else 'click special_attack']
            trace.events.clear()
        rematch = OperationExecutor(fresh.op_list, time.time())
        result = rematch.run_async()
        try:
            assert fresh_hold.entered.wait(2)
            gate.resume.set()
            worker.result(timeout=2)
            assert trace.controller._touch_owner == attribute
            assert trace.controller._touch_held
            assert trace.events == OPENER[: 3 if start else 1]
            assert (
                op.state_record_service.get_state_recorder(STAGE).last_record_time < 1
            )
        finally:
            fresh_hold.resume.set()
            assert result.result(timeout=3)
        assert trace.events == OPENER
        assert not trace.controller._touch_held
        assert op.state_record_service.get_state_recorder(STAGE).last_record_time > 0
    finally:
        gate.resume.set()
        fresh_hold.resume.set()
        op.stop_running()


@pytest.mark.parametrize('touch', [True, False], ids=['touch', 'keyboard'])
@pytest.mark.parametrize('assist', [False, True], ids=['basic', 'assist'])
def test_stop_at_click_boundary(
    runtime: tuple[Trace, AutoBattleOperator],
    monkeypatch: pytest.MonkeyPatch,
    assist: bool,
    touch: bool,
) -> None:
    trace, op = runtime
    trace.controller.touch_ui_enabled = touch
    trace.observe('自定义-开场连招完成')
    scene = op.trigger_2_scene[PROMPT] if assist else op.normal_scene
    attribute = 'switch_next' if assist else 'normal_attack'
    send = getattr(trace.controller, attribute)
    gate = Gate()

    def pause(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        if not gate.entered.is_set():
            gate.pause()
        send(press, press_time, release)

    def match() -> OperationExecutor:
        trace.battle.agent_context.team_info = TeamInfo(TEAM)
        trace.observe('前台-蕾米埃尔')
        if assist:
            trace.observe(TARGET)
            trace.observe(PROMPT)
        info = scene.match_execution(time.time())
        assert info is not None
        return OperationExecutor(info.op_list, time.time())

    monkeypatch.setattr(trace.controller, attribute, pause)
    old = match()
    result = old.run_async()
    try:
        worker = paused_worker(old, gate)
        assert not old.stop()
        assert not result.result(timeout=2)
        assert not trace.events
        assert match().run_async().result(timeout=2)
        keys = trace.controller.action_keys
        basic = 'click basic' if touch else f'key {keys["normal_attack"]}'
        switch = 'click switch_next' if touch else f'key {keys["switch_next"]}'
        # Native Next clears these keyboard bindings before the switch.
        cleared = (
            'dodge',
            'normal_attack',
            'special_attack',
            'move_w',
            'move_s',
            'move_a',
            'move_d',
        )
        releases = [] if touch else [f'release {keys[name]}' for name in cleared]
        expected = [switch] if assist else [basic] * 3 + releases + [switch]
        assert trace.events == expected
        recorder = op.state_record_service.get_state_recorder(
            '按键-切换角色-下一个' if assist else BASIC
        )
        last_call = recorder.last_record_time
        gate.resume.set()
        worker.result(timeout=2)
        assert trace.events == expected
        assert recorder.last_record_time == last_call
    finally:
        gate.resume.set()
        old.stop()


@pytest.mark.parametrize(
    'button, attribute, route',
    [(BASIC, 'normal_attack', 'basic'), (SPECIAL, 'special_attack', 'special_attack')],
)
def test_cleanup_and_timed_finalizer_cannot_lift_another_touch(
    runtime: tuple[Trace, AutoBattleOperator],
    monkeypatch: pytest.MonkeyPatch,
    button: str,
    attribute: str,
    route: str,
) -> None:
    trace, op = runtime
    action = op.get_atomic_op(OperationDef({'op_name': f'{button}-按下', 'press': 0.5}))
    timed = Gate()
    monkeypatch.setattr(zzz_pc_controller, 'time', SimpleNamespace(sleep=timed.pause))
    attack = getattr(trace.controller, attribute)
    old = OperationExecutor([action], time.time())
    result = old.run_async()
    try:
        worker = paused_worker(old, timed)
        assert trace.events == [f'down {route}']
        # A direct caller replaces this touch before the old press gets cancelled.
        attack(release=True)
        attack(press=True)
        assert not old.stop()
        assert not result.result(timeout=2)
        assert trace.controller._touch_held
        timed.resume.set()
        worker.result(timeout=2)
        assert trace.events == [f'down {route}', 'up', f'down {route}']
        assert trace.controller._touch_owner == attribute
        attack(release=True)
        assert not trace.controller._touch_held
        assert trace.events == [f'down {route}', 'up'] * 2
    finally:
        timed.resume.set()
        old.stop()


# Trace normally intercepts these methods. Restore them for tests below so that
# the final mouse writes, including the one after the settle delay, are observed.
REAL_TAP = PcControllerBase.btn_tap
REAL_PRESS = PcControllerBase.btn_press
REAL_CLICK = PcControllerBase.click
REAL_DOWN = PcControllerBase.touch_down
REAL_UP = PcControllerBase.touch_up


def prepare_mouse(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    target: Point,
    gate: Gate,
    *,
    after_press: bool = False,
) -> None:
    controller = trace.controller
    cursor = Point(0, 0)
    buttons = {
        controller.TOUCH_NORMAL_ATTACK.tuple(): 'basic',
        controller.TOUCH_BUTTON_POS['special_attack'].tuple(): 'special_attack',
        controller.TOUCH_BUTTON_POS['switch_next'].tuple(): 'switch_next',
    }

    def move(x: int, y: int) -> None:
        nonlocal cursor
        cursor = Point(x, y)

    def settle(seconds: float) -> None:
        if (
            cursor.tuple() == target.tuple()
            and not gate.entered.is_set()
            and controller._touch_held == after_press
        ):
            gate.pause()

    def click(press_time: float) -> None:
        trace.events.append(f'click {buttons[cursor.tuple()]}')

    def press(button: str) -> None:
        assert button == 'left'
        trace.events.append(f'down {buttons[cursor.tuple()]}')

    def release(button: str) -> None:
        assert button == 'left'
        trace.events.append('up')

    mouse = SimpleNamespace(
        nudge_cursor=lambda: None, click=click, press=press, release=release
    )
    window = SimpleNamespace(game2win_pos=lambda pos: pos, is_win_active=True)
    monkeypatch.setattr(controller, 'game_win', window)
    monkeypatch.setattr(controller, '_get_mac_virtual_hid_mouse', lambda: mouse)
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(
        pc_controller_base,
        'pyautogui',
        SimpleNamespace(moveTo=move, position=lambda: cursor),
    )

    def read_cursor() -> tuple[float, float] | None:
        position = pc_controller_base.pyautogui.position()
        return (position.x, position.y) if position is not None else None

    monkeypatch.setattr(pc_controller_base, 'read_mac_cursor_position', read_cursor)
    monkeypatch.setattr(pc_controller_base, 'time', SimpleNamespace(sleep=settle))
    monkeypatch.setattr(PcControllerBase, 'click', REAL_CLICK)
    monkeypatch.setattr(PcControllerBase, 'touch_down', REAL_DOWN)
    monkeypatch.setattr(PcControllerBase, 'touch_up', REAL_UP)


@pytest.mark.parametrize('preempt', [False, True], ids=['stop', 'priority'])
@pytest.mark.parametrize(
    'action',
    [
        'basic',
        'next',
        'assist',
        'basic_down',
        'special_down',
        'basic_sent',
        'special_sent',
    ],
)
def test_cancel_during_mouse_settle(
    runtime: tuple[Trace, AutoBattleOperator],
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    preempt: bool,
) -> None:
    trace, op = runtime
    controller = trace.controller
    gate = Gate()
    target = controller.TOUCH_NORMAL_ATTACK
    expected: list[str] = []
    if action in ('next', 'assist'):
        target = controller.TOUCH_BUTTON_POS['switch_next']
    if action == 'next':
        expected = ['click basic'] * 3
    if action.startswith('special_'):
        target = controller.TOUCH_BUTTON_POS['special_attack']
        expected = ['down basic', 'up']
    after_press = action.endswith('_sent')
    if after_press:
        expected.append(
            'down basic' if action == 'basic_sent' else 'down special_attack'
        )
    prepare_mouse(trace, monkeypatch, target, gate, after_press=after_press)

    service = op.state_record_service
    scene = op.normal_scene
    if action in ('basic', 'next', 'assist'):
        service._update_state_recorder(StateRecord('自定义-开场连招完成', time.time()))
    if action == 'assist':
        scene = op.trigger_2_scene[PROMPT]
        service._update_state_recorder(StateRecord(TARGET, time.time()))
        service._update_state_recorder(StateRecord(PROMPT, time.time()))
    info = scene.match_execution(time.time())
    assert info is not None
    info.priority = scene.priority
    completed: Queue[Future[bool]] = Queue()
    complete = op._on_task_done

    def finish(future: Future[bool]) -> None:
        complete(future)
        completed.put(future)

    monkeypatch.setattr(op, '_on_task_done', finish)
    op._input_token = op._input_admission.start()
    assert op._input_token is not None
    op.is_running = True
    with op._task_lock:
        old = op._start_task(info, id(scene), time.time())
    old.add_done_callback(finish)
    run = op.running_executor
    try:
        worker = paused_worker(run, gate)
        assert trace.events == expected
        current = run._current_op
        first = run._async_ops[0] if run._async_ops else current
        with ThreadPoolExecutor(max_workers=1) as pool:
            if preempt:
                # The stock Chain scene outranks both the opener and slot-2 Assist.
                service._update_state_recorder(
                    StateRecord('连携技-1-蕾米埃尔', time.time())
                )
                stopped = pool.submit(op._trigger_scene, '按键可用-连携技')
            else:
                stopped = pool.submit(op.stop_running)
            try:
                assert first._dispatch.cancelled.wait(2)
                signalled = current._dispatch.cancelled.is_set()
                if not current.async_op:
                    stopped.result(timeout=2)
            finally:
                gate.resume.set()
            stopped.result(timeout=2)
        worker.result(timeout=2)
        assert not old.result(timeout=2)
        if after_press:
            expected.append('up')
        if preempt:
            assert sorted(completed.get(timeout=2).result() for _ in range(2)) == [
                False,
                True,
            ]
            assert op.current_execution_info.trigger == '按键可用-连携技'
            expected.append('key q')
        assert signalled
        assert trace.events == expected
        assert not controller._touch_held
        assert controller._touch_owner is None
        assert service.get_state_recorder(STAGE).last_record_time < 1
        trace.run({'op_name': SPECIAL})
        assert trace.events == [*expected, 'click special_attack']
    finally:
        gate.resume.set()
        op.stop_running()


def test_switch_next_reports_touch_acceptance_and_keyboard_fallback(
    runtime: tuple[Trace, AutoBattleOperator],
) -> None:
    trace, _ = runtime
    controller = trace.controller
    assert controller.switch_next() is True
    controller.normal_attack(press=True)
    assert controller.switch_next() is False
    controller.normal_attack(release=True)
    controller.touch_ui_enabled = False
    assert controller.switch_next() is None
    assert trace.events == [
        'click switch_next',
        'down basic',
        'up',
        f'key {controller.action_keys["switch_next"]}',
    ]


def test_queued_special_cannot_start_during_earlier_cleanup(
    runtime: tuple[Trace, AutoBattleOperator], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, op = runtime
    info = op.normal_scene.match_execution(time.time())
    assert info is not None
    queued, cleanup = Gate(), Gate()
    pause_attack(
        trace, monkeypatch, info.op_list[9], 'special_attack', 'queued', queued
    )
    run = OperationExecutor(info.op_list, time.time())
    old = run.run_async()
    worker = paused_worker(run, queued)
    attack = trace.controller.normal_attack

    def block_release(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        if release and not cleanup.entered.is_set():
            cleanup.pause()
        attack(press, press_time, release)

    monkeypatch.setattr(trace.controller, 'normal_attack', block_release)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stopped = pool.submit(run.stop)
        try:
            assert cleanup.entered.wait(2)
            queued.resume.set()
            worker.result(timeout=2)
            assert trace.events == ['down basic', 'up']
            assert not trace.controller._touch_held
        finally:
            queued.resume.set()
            cleanup.resume.set()
        assert not stopped.result(timeout=2)
    assert not old.result(timeout=2)
    assert trace.events == ['down basic', 'up']


@pytest.mark.parametrize(
    'key, method, event',
    [
        ('mouse_left', REAL_TAP, 'click'),
        ('mouse_left', REAL_PRESS, 'press'),
        ('space', REAL_TAP, 'key tap'),
        ('space', REAL_PRESS, 'key down'),
    ],
)
def test_mac_binding_checks_after_device_lookup(
    runtime: tuple[Trace, AutoBattleOperator],
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    method: Callable[[PcControllerBase, str], None],
    event: str,
) -> None:
    trace, _ = runtime
    controller = trace.controller
    controller.touch_ui_enabled = False
    dispatch = ButtonDispatch()

    def device() -> SimpleNamespace:
        dispatch.cancelled.set()
        return SimpleNamespace(
            click=lambda button: trace.events.append('click'),
            press=lambda button: trace.events.append('press'),
            key_tap=lambda code, duration: trace.events.append('key tap'),
            key_down=lambda code: trace.events.append('key down'),
        )

    monkeypatch.setattr(controller, '_get_mac_virtual_hid_mouse', device)
    monkeypatch.setattr(controller, 'game_win', SimpleNamespace(is_win_active=True))
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    with dispatch.bind():
        method(controller, key)
    assert trace.events == []
    # The same device must remain available to unrelated callers.
    method(controller, key)
    assert trace.events == [event]
