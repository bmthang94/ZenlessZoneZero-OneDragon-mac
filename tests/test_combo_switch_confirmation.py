"""Check the next real match after an intercepted PlayCover switch."""

from __future__ import annotations

import time
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import yaml
from test_combo_touch import ASSIST, BASIC, NEXT, PROMPT, SWITCH, TEAM, Trace
from test_combo_touch_cancel import TARGET, FastWait, Gate, paused_worker
from test_combo_touch_cancel import runtime as runtime

from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.controller.pc_controller_base import PcControllerBase
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.model import Rule, Step
from zzz_od.application.battle_assistant.combo_editor.rules import compile_rules
from zzz_od.application.battle_assistant.combo_editor.storage import (
    load_draft,
    save_new,
)
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle import auto_battle_context
from zzz_od.auto_battle.atomic_op import wait
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.game_data.agent import AgentEnum

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from concurrent.futures import Future

    from one_dragon.base.geometry.point import Point

AGENTS = {entry.value.agent_name: entry.value for entry in AgentEnum}
DONE = '自定义-开场连招完成'
CHAIN = '按键可用-连携技'
READY = '按键可用-特殊攻击'
CLICK = 'click switch_next'
REJECT = 'rejected switch_next'


def frame(trace: Trace, slot: int = 0, *, special_ready: bool = True) -> float:
    when = time.time()
    agents = [(AGENTS[name], None) for name in TEAM[slot:] + TEAM[:slot]]
    context = trace.battle.agent_context
    assert context.team_info.update_agent_list(
        agents, [0] * 3, [int(special_ready), 0, 0], [0] * 3, when
    )
    trace.battle.state_record_service.batch_update_states(
        context._get_agent_state_records(when)
    )
    return when


def intercept(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, result: Callable[[], bool]
) -> None:
    click = PcControllerBase.click

    def attempt(
        controller: PcControllerBase, pos: Point, press_time: float, pc_alt: bool
    ) -> bool:
        if pos == trace.controller.TOUCH_BUTTON_POS['switch_next'] and not result():
            trace.events.append(REJECT)
            return False
        return click(controller, pos, press_time, pc_alt)

    monkeypatch.setattr(PcControllerBase, 'click', attempt)


def unchanged(trace: Trace, when: float) -> None:
    team = trace.battle.agent_context.team_info
    assert [info.agent.agent_name for info in team.agent_list] == TEAM
    assert team.observed_at == when and team.switched_at == 0
    record = trace.battle.state_record_service.get_state_recorder
    assert (
        record(READY).last_record_time
        == record(f'前台-{TEAM[0]}').last_record_time
        == when
    )
    for state in (NEXT, f'前台-{TEAM[1]}', f'前台-{TEAM[2]}', f'切换角色-{TEAM[1]}'):
        assert record(state).last_record_time < 1


def match(op: AutoBattleOperator, label: str, event: str = '') -> OperationExecutor:
    scene = op.trigger_2_scene[event] if event else op.normal_scene
    info = scene.match_execution(time.time())
    assert info is not None and label in info.expr_display
    return OperationExecutor(info.op_list, time.time())


@pytest.mark.parametrize('assist', [False, True])
@pytest.mark.parametrize('cancel', [False, True])
def test_original_m2_rematches_observed_front(
    runtime: tuple[Trace, AutoBattleOperator],
    monkeypatch: pytest.MonkeyPatch,
    assist: bool,
    cancel: bool,
) -> None:
    trace, op = runtime
    initial = frame(trace)
    trace.observe(DONE)
    if assist:
        trace.observe(TARGET)
        trace.observe(PROMPT)
    prefix = [] if assist else ['click basic'] * 3
    fallback = 'Remielle Fallback Basic'
    first = match(op, 'Quick Assist' if assist else fallback, PROMPT if assist else '')
    results = iter([False, True] if cancel else [False, False, True])
    intercept(trace, monkeypatch, lambda: next(results))
    if cancel:
        cancel_before_click(trace, first)
    else:
        assert first.run_async().result(timeout=3)
        prefix.append(REJECT)
    assert trace.events == prefix
    unchanged(trace, initial)
    for outcome in (REJECT, CLICK):
        assert match(op, fallback).run_async().result(timeout=3)
        prefix.extend(['click basic'] * 3 + [outcome])
        assert trace.events == prefix
        if outcome == REJECT:
            unchanged(trace, initial)
    frame(trace, 1, special_ready=False)
    assert match(op, 'Phoenix Basic Attack x4').run_async().result(timeout=3)
    assert trace.events == prefix + ['click basic'] * 4


def test_original_m2_uses_special_when_phoenix_is_ready(
    runtime: tuple[Trace, AutoBattleOperator],
) -> None:
    trace, op = runtime
    trace.observe(DONE)
    frame(trace, 1, special_ready=True)
    match(op, 'Phoenix EX Special Chain')


@pytest.fixture
def trace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Trace]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    monkeypatch.setattr(wait, 'threading', SimpleNamespace(Event=FastWait))
    result = Trace(monkeypatch)
    yield result
    if result.battle.auto_op:
        result.battle.auto_op.dispose()


def editor(
    trace: Trace,
    guard: str = 'unguarded',
    *,
    entry: list[Step] | None = None,
    priority: bool = False,
) -> AutoBattleOperator:
    basic = Step('basic')
    special = Step('special', condition='special_ready')
    responses = {
        'unguarded': [basic],
        'leading': [special, basic],
        'wrapped': [basic, special],
    }
    agents = ['remielle', 'phoenix', 'velina']
    preset = compile_rules(
        agents,
        {
            'remielle': entry or [Step('switch_next')],
            'phoenix': responses[guard],
            'velina': [basic, basic],
        },
        [Rule(name, name) for name in agents],
    )
    name = 'Offline switch'
    if priority:
        preset['scenes'].extend(
            [
                {
                    'triggers': [PROMPT],
                    'priority': 95,
                    'handlers': [
                        {'states': f'[{PROMPT}]', 'operations': [{'op_name': ASSIST}]}
                    ],
                },
                {
                    'triggers': [CHAIN],
                    'priority': 98,
                    'handlers': [{'states': '', 'operations': [{'op_name': BASIC}]}],
                },
            ]
        )
        with pytest.raises(ValueError, match='Quick Assist'):
            validate_touch_preset(preset)
        path = os_utils.get_path_under_work_dir('config', 'auto_battle')
        (Path(path) / f'{name}.yml').write_text(
            yaml.safe_dump(preset), encoding='utf-8'
        )
    else:
        validate_touch_preset(preset)
        assert save_new(name, preset) == name
        for merged in (True, False):
            assert load_draft(name, use_merged_file=merged) == preset
    op = AutoBattleOperator(trace.battle, 'auto_battle', name)
    trace.battle.auto_op = op
    op.init()
    assert op.get_template_name() == name
    return op


@pytest.mark.parametrize(
    'guard,response',
    [
        ('unguarded', ['click basic']),
        ('leading', ['click special_attack', 'click basic']),
        ('wrapped', ['click basic', 'click special_attack']),
    ],
)
def test_next_match_waits_for_a_new_frame(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, guard: str, response: list[str]
) -> None:
    op = editor(trace, guard)
    initial = frame(trace)
    context = trace.battle.agent_context
    late = context._get_agent_state_records(initial)
    cancel_before_click(trace, match(op, 'remielle'))
    unchanged(trace, initial)
    results = iter([False, True, True])
    intercept(trace, monkeypatch, lambda: next(results))
    assert match(op, 'remielle').run_async().result(timeout=2)
    unchanged(trace, initial)
    for front in (0, 1):
        assert match(op, 'remielle').run_async().result(timeout=2)
        assert op.normal_scene.match_execution(time.time()) is None
        op.state_record_service.batch_update_states(late)
        assert op.normal_scene.match_execution(time.time()) is None
        assert op.state_record_service.get_state_recorder(READY).last_record_time < 1
        for stale in (initial, context.team_info.switched_at):
            assert not context.team_info.update_agent_list(
                [(AGENTS[name], None) for name in TEAM],
                [0] * 3,
                [1] * 3,
                [1] * 3,
                stale,
            )
        frame(trace, front)
    assert match(op, 'phoenix').run_async().result(timeout=2)
    assert trace.events == [REJECT, CLICK, CLICK, *response]


def cancel_before_click(trace: Trace, run: OperationExecutor) -> None:
    with pytest.MonkeyPatch.context() as patch:
        gate = pause_switch(trace, patch)
        future = run.run_async()
        try:
            worker = paused_worker(run, gate)
            assert not run.stop() and not future.result(timeout=2)
        finally:
            gate.resume.set()
        worker.result(timeout=2)


def pause_switch(trace: Trace, patch: pytest.MonkeyPatch) -> Gate:
    gate = Gate()
    send = trace.controller.switch_next

    def pause(*args: object, **kwargs: object) -> bool | None:
        if not gate.entered.is_set():
            gate.pause()
        return send(*args, **kwargs)

    patch.setattr(trace.controller, 'switch_next', pause)
    return gate


@pytest.mark.parametrize('assist', [False, True])
def test_priority_cancellation_cannot_advance_the_next_switch(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, assist: bool
) -> None:
    op = editor(trace, priority=True)
    initial = frame(trace)
    gate = pause_switch(trace, monkeypatch)
    complete = op._on_task_done
    finished: Queue[Future[bool]] = Queue()

    def done(future: Future[bool]) -> None:
        complete(future)
        finished.put(future)

    monkeypatch.setattr(op, '_on_task_done', done)
    op._input_token = op._input_admission.start()
    assert op._input_token is not None
    op.is_running = True
    try:
        if assist:
            trace.observe(TARGET)
            trace.observe(PROMPT)
        else:
            info = op.normal_scene.match_execution(time.time())
            assert info is not None
            info.priority = op.normal_scene.priority
            with op._task_lock:
                old = op._start_task(info, id(op.normal_scene), time.time())
            old.add_done_callback(done)
        assert gate.entered.wait(2)
        worker = paused_worker(op.running_executor, gate)
        trace.observe(CHAIN)
        assert sorted(finished.get(timeout=2).result() for _ in range(2)) == [
            False,
            True,
        ]
        assert op.current_execution_info.trigger == CHAIN
        assert trace.events == ['click basic']
        unchanged(trace, initial)
    finally:
        gate.resume.set()
        op.stop_running()
    worker.result(timeout=2)
    results = iter([False, True])
    intercept(trace, monkeypatch, lambda: next(results))
    assert match(op, 'remielle').run_async().result(timeout=2)
    unchanged(trace, initial)
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert op.normal_scene.match_execution(time.time()) is None
    frame(trace, 1)
    assert match(op, 'phoenix').run_async().result(timeout=2)
    assert trace.events == ['click basic', REJECT, CLICK, 'click basic']


@pytest.mark.parametrize('action', [NEXT, ASSIST, SWITCH])
@pytest.mark.parametrize('accepted', [False, True])
def test_a_new_team_during_input_wins(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, action: str, accepted: bool
) -> None:
    op = editor(trace)
    frame(trace)
    trace.observe(TARGET)
    trace.observe(PROMPT)

    def during_input() -> bool:
        frame(trace, 2)
        return accepted

    intercept(trace, monkeypatch, during_input)
    trace.run({'op_name': action, 'agent_name': TEAM[1]})
    assert [
        i.agent.agent_name for i in trace.battle.agent_context.team_info.agent_list
    ] == [
        TEAM[2],
        TEAM[0],
        TEAM[1],
    ]
    if accepted:
        assert op.normal_scene.match_execution(time.time()) is None
        frame(trace, 2)
    assert match(op, 'velina').run_async().result(timeout=2)
    assert trace.events == [CLICK if accepted else REJECT, 'click basic', 'click basic']


@pytest.mark.parametrize('slot', [None, 0, 1, 2])
def test_same_leaf_keeps_explicit_order_and_checks_the_intended_front(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, slot: int | None
) -> None:
    op = editor(
        trace,
        entry=[
            Step('switch_next'),
            Step('special', condition='special_ready'),
            Step('basic'),
        ],
    )
    frame(trace)

    def during_input() -> bool:
        if slot is not None:
            frame(trace, slot)
        return True

    intercept(trace, monkeypatch, during_input)
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert trace.events == [CLICK, 'click basic']
    assert op.normal_scene.match_execution(time.time()) is None
    if slot is not None:
        frame(trace, slot)
        match(op, ['remielle', 'phoenix', 'velina'][slot])


def test_named_rejection_and_keyboard_prediction(
    trace: Trace, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = editor(trace)
    initial = frame(trace)
    intercept(trace, monkeypatch, lambda: False)
    action = {'op_name': SWITCH, 'agent_name': TEAM[1]}
    trace.run(action)
    unchanged(trace, initial)
    trace.controller.touch_ui_enabled = False
    trace.run(action)
    assert match(op, 'phoenix').run_async().result(timeout=2)
    keys = trace.controller.action_keys
    assert trace.events == [
        REJECT,
        f'key {keys["switch_next"]}',
        f'key {keys["normal_attack"]}',
    ]


def test_pending_switch_cannot_restore_an_old_frame_on_resume(
    trace: Trace, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = editor(trace)
    battle = trace.battle
    old = frame(trace)
    late = battle.agent_context._get_agent_state_records(old)
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert op.normal_scene.match_execution(time.time()) is None
    monkeypatch.setattr(battle, 'start_context_async', lambda: None)
    monkeypatch.setattr(battle, 'stop_context', lambda: None)
    battle.stop_auto_battle()
    finished: Queue[Future[bool]] = Queue()
    complete = op._on_task_done

    def done(future: Future[bool]) -> None:
        complete(future)
        finished.put(future)

    monkeypatch.setattr(op, '_on_task_done', done)
    battle.resume_auto_battle()
    try:
        battle.state_record_service.batch_update_states(late)
        assert op.normal_scene.match_execution(time.time()) is None
        frame(trace, 1)
        assert finished.get(timeout=2).result()
    finally:
        battle.stop_auto_battle()
    assert trace.events == [CLICK, 'click basic']


def test_frame_captured_at_the_switch_boundary_cannot_confirm_it(
    trace: Trace, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = editor(trace)
    timestamp = frame(trace)
    late = trace.battle.agent_context._get_agent_state_records(timestamp)
    monkeypatch.setattr(
        auto_battle_context, 'time', SimpleNamespace(time=lambda: timestamp)
    )
    trace.battle.switch_next()
    op.state_record_service.batch_update_states(late)
    assert op.normal_scene.match_execution(time.time()) is None
    assert trace.events == [CLICK]
