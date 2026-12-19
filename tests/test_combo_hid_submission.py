"""Exercise touch switches through the real Mac command lock and an intercepted pipe."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock, current_thread
from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np
import pytest
from test_combo_switch_confirmation import (
    AGENTS,
    READY,
    editor,
    frame,
    match,
    unchanged,
)
from test_combo_switch_confirmation import trace as trace
from test_combo_touch import ASSIST, BASIC, NEXT, PROMPT, SPECIAL, SWITCH, TEAM, Trace
from test_combo_touch_cancel import TARGET, Gate, prepare_mouse

from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.controller import macos_vhid, pc_controller_base
from one_dragon.base.controller.macos_vhid import MacVirtualHIDMouse
from zzz_od.application.battle_assistant.combo_editor.model import Step
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum

if TYPE_CHECKING:
    from collections.abc import Callable


class Pipe:
    def __init__(self, trace: Trace, patch: pytest.MonkeyPatch) -> None:
        controller = trace.controller
        self.gate = Gate()
        self.gate.resume.set()
        prepare_mouse(
            trace, patch, controller.TOUCH_BUTTON_POS['switch_next'], self.gate
        )
        self.writes: list[str] = []
        self.positions: list[tuple[int, int]] = []
        self.on_ack: Callable[[], None] | None = None
        self.response = 'OK'
        self.closed_pipes = 0
        self.mouse = self.new_mouse()
        patch.setattr(controller, '_get_mac_virtual_hid_mouse', lambda: self.mouse)

    def new_mouse(self) -> MacVirtualHIDMouse:
        closed = False

        def close_stdin() -> None:
            nonlocal closed
            if not closed:
                self.closed_pipes += 1
                closed = True

        def wait(timeout: float) -> int:
            assert closed
            return 0

        # Never launch the native client. Exercise its real locking and protocol.
        mouse = object.__new__(MacVirtualHIDMouse)
        mouse._pipe_retired = False
        mouse._process = SimpleNamespace(
            poll=lambda: 0 if closed else None, wait=wait, stdout=None,
            stdin=SimpleNamespace(write=lambda line: self.write(line), flush=self.flush, close=close_stdin),
        )
        mouse._lock = Lock()
        mouse.nudge_cursor = lambda: None
        mouse._read_line = lambda timeout: 'CLOSED' if closed else self.read(timeout)
        return mouse

    def write(self, line: str) -> int:
        self.writes.append(line.strip())
        self.positions.append(pc_controller_base.pyautogui.position().tuple())
        return len(line)

    def flush(self) -> None:
        pass

    def read(self, timeout: float) -> str:
        callback, self.on_ack = self.on_ack, None
        if callback is not None:
            callback()
        if self.response == 'timeout':
            raise TimeoutError('no acknowledgement')
        return self.response

    def block_command(self, patch: pytest.MonkeyPatch) -> Event:
        entered = Event()
        send = self.mouse._send_command

        def before_lock(command: str, button: str, duration_ms: int) -> None:
            entered.set()
            send(command, button, duration_ms)

        patch.setattr(self.mouse, '_send_command', before_lock)
        return entered


def switch(trace: Trace, name: str) -> OperationExecutor:
    trace.observe(TARGET)
    trace.observe(PROMPT)
    action = {'op_name': name}
    if name == SWITCH:
        action['agent_name'] = TEAM[1]
    native = trace.battle.atomic_op_factory.get_atomic_op(
        OperationDef(action), team_names=TEAM
    )
    return OperationExecutor([native], time.time())


@pytest.mark.parametrize('name', [NEXT, ASSIST, SWITCH])
@pytest.mark.parametrize('stage', ['settle', 'lock', 'ack'])
def test_only_a_frame_after_the_click_can_confirm_the_front(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    stage: str,
) -> None:
    op = editor(trace)
    initial = frame(trace)
    pipe = Pipe(trace, monkeypatch)
    run = switch(trace, name)
    service = op.state_record_service
    context = trace.battle.agent_context
    if stage == 'ack':
        gate = Gate()
        pipe.on_ack = gate.pause
    elif stage == 'settle':
        gate = pipe.gate
        gate.resume.clear()
    else:
        gate = Gate()
        gate.entered = pipe.block_command(monkeypatch)
        pipe.mouse._lock.acquire()
    try:
        result = run.run_async()
        assert gate.entered.wait(2)
        assert pipe.writes == (['click 1 100'] if stage == 'ack' else [])
        captured = frame(trace, 1)
        late = context._get_agent_state_records(captured)
        assert context.team_info.switched_at == 0
    finally:
        if stage == 'lock':
            pipe.mouse._lock.release()
        gate.resume.set()
    assert result.result(timeout=2)
    assert pipe.writes == ['click 1 100']
    cutoff = context.team_info.last_touch_at
    assert cutoff == service.last_touch_at > initial
    if stage == 'ack':
        assert captured > cutoff
    else:
        assert captured <= cutoff
        service.batch_update_states(late)
        assert op.normal_scene.match_execution(time.time()) is None
        assert service.get_state_recorder(READY).last_record_time < 1
        assert service.get_state_recorder(BattleStateEnum.STATUS_OBSERVED_HUD.value).last_record_time < 1
        assert service.get_state_recorder(f'后台-1-{TEAM[2]}').last_record_time < 1
        captured = frame(trace, 1)
    for state in (READY, BattleStateEnum.STATUS_OBSERVED_HUD.value, f'后台-1-{TEAM[2]}'):
        assert service.get_state_recorder(state).last_record_time == captured
    match(op, 'phoenix')


@pytest.mark.parametrize('when', ['settle', 'equal', 'ack'])
def test_ordered_suffix_only_uses_readiness_after_submission(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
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
    pipe = Pipe(trace, monkeypatch)
    if when == 'settle':
        pipe.gate.resume.clear()
    elif when == 'ack':
        pipe.on_ack = lambda: frame(trace, 1)
    else:
        fixed = time.time()
        monkeypatch.setattr(macos_vhid, 'time', SimpleNamespace(time=lambda: fixed))

        def equal_frame() -> None:
            context = trace.battle.agent_context
            agents = [(AGENTS[name], None) for name in TEAM[1:] + TEAM[:1]]
            assert context.team_info.update_agent_list(
                agents, [0] * 3, [1, 0, 0], [0] * 3, fixed
            )
            op.state_record_service.batch_update_states(
                context._get_agent_state_records(fixed)
            )

        pipe.on_ack = equal_frame
    run = match(op, 'remielle')
    try:
        future = run.run_async()
        if when == 'settle':
            assert pipe.gate.entered.wait(2)
            frame(trace, 1)
    finally:
        pipe.gate.resume.set()
    assert future.result(timeout=2)
    controller = trace.controller
    positions = controller.TOUCH_BUTTON_POS
    assert pipe.positions == [
        positions['switch_next'].tuple(),
        *([positions['special_attack'].tuple()] if when == 'ack' else []),
        controller.TOUCH_NORMAL_ATTACK.tuple(),
    ]
    if when != 'ack':
        assert op.normal_scene.match_execution(time.time()) is None
        assert op.state_record_service.get_state_recorder(READY).last_record_time < 1
    if when == 'equal':
        assert trace.battle.agent_context.team_info.last_touch_at == fixed
        for state in (BattleStateEnum.STATUS_OBSERVED_HUD.value, f'后台-1-{TEAM[2]}'):
            assert op.state_record_service.get_state_recorder(state).last_record_time < 1


@pytest.mark.parametrize('response', ['ERROR rejected', 'timeout'])
def test_unacknowledged_write_does_not_commit_the_switch(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    response: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    op = editor(trace)
    initial = frame(trace)
    pipe = Pipe(trace, monkeypatch)
    pipe.response = response
    assert match(op, 'remielle').run_async().result(timeout=2)
    unchanged(trace, initial)
    assert op.state_record_service.last_touch_at == -1
    if response == 'timeout':
        pipe.mouse.close()
        pipe.mouse = pipe.new_mouse()
    pipe.response = 'OK'
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert pipe.writes == ['click 1 100'] * 2
    outcomes = [line for line in caplog.messages if line.startswith('PlayCover trace next_result ')]
    assert len(outcomes) == 2
    assert "outcome='write_unconfirmed'" in outcomes[0]
    assert 'submitted_at=None' in outcomes[0] and 'write_attempted_at=None' not in outcomes[0]
    assert "outcome='acknowledged'" in outcomes[1] and 'submitted_at=None' not in outcomes[1]
    assert op.normal_scene.match_execution(time.time()) is None


def test_move_acknowledgements_do_not_confirm_special_tap(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    pipe = Pipe(trace, monkeypatch)
    monkeypatch.setattr(pipe.mouse, 'nudge_cursor', lambda: MacVirtualHIDMouse.nudge_cursor(pipe.mouse))
    replies = iter(('OK', 'OK'))

    def read_ack(timeout: float) -> str:
        if pipe.writes[-1].startswith('click '):
            raise TimeoutError('injected missing click acknowledgement')
        return next(replies)

    monkeypatch.setattr(pipe.mouse, '_read_line', read_ack)
    tap = trace.battle.atomic_op_factory.get_atomic_op(OperationDef({'op_name': SPECIAL}))
    assert OperationExecutor([tap], time.time()).run_async().result(timeout=3)
    assert pipe.writes == ['move -1 0', 'move 1 0', 'click 1 100']
    assert next(replies, None) is None
    assert trace.battle.state_record_service.latest_trace_record(SPECIAL) is None
    events = caplog.messages
    request, = (event for event in events if event.startswith('PlayCover trace input_request '))
    result, = (event for event in events if event.startswith('PlayCover trace special_tap_result '))
    assert request.split()[3] == result.split()[3]
    assert "outcome='ack_timeout'" in result and 'reply_at=None' in result


@pytest.mark.parametrize('hold', [False, True])
def test_cancel_while_waiting_for_the_command_lock(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    hold: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    op = editor(trace)
    initial = frame(trace)
    pipe = Pipe(trace, monkeypatch)
    entered = pipe.block_command(monkeypatch)
    run = switch(trace, f'{BASIC}-按下' if hold else NEXT)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pipe.mouse._lock:
            task = run.run_async()
            assert entered.wait(2)
            with run._op_lock:
                worker = run._worker
                dispatch = run._current_op._dispatch
            stop = pool.submit(run.stop)
            assert dispatch.cancelled.wait(2)
        assert not stop.result(timeout=2)
        worker.result(timeout=2)
    assert not task.result(timeout=2)
    assert pipe.writes == []
    assert any(line.startswith('PlayCover trace input_cancelled ') for line in caplog.messages)
    assert not any(line.startswith(('PlayCover trace next_result ', 'PlayCover trace press_result '))
                   for line in caplog.messages)
    unchanged(trace, initial)
    assert not trace.controller._touch_held
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert pipe.writes == ['click 1 100']


def test_consecutive_switches_keep_separate_submission_times(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    op = editor(trace, entry=[Step('switch_next'), Step('switch_next')])
    frame(trace)
    pipe = Pipe(trace, monkeypatch)
    observed: list[float] = []

    def after_first_write() -> None:
        observed.append(frame(trace, 1))

    pipe.on_ack = after_first_write
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert pipe.writes == ['click 1 100'] * 2
    next_results = [
        message for message in caplog.messages
        if message.startswith('PlayCover trace next_result ')
    ]
    assert len(next_results) == 2
    assert op.state_record_service.last_touch_at > observed[0]
    assert op.normal_scene.match_execution(time.time()) is None
    frame(trace, 2)
    match(op, 'velina')


def test_stop_after_press_does_not_cancel_release(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    pipe = Pipe(trace, monkeypatch)
    run = switch(trace, f'{BASIC}-按下')
    gate = Gate()
    pipe.on_ack = gate.pause
    task = run.run_async()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert gate.entered.wait(2)
            with run._op_lock:
                worker = run._worker
                dispatch = run._current_op._dispatch
            stop = pool.submit(run.stop)
            assert dispatch.cancelled.wait(2)
            assert pipe.writes == ['press 1 0']
        finally:
            gate.resume.set()
        assert not stop.result(timeout=2)
        worker.result(timeout=2)
    assert not task.result(timeout=2)
    assert pipe.writes == ['press 1 0', 'release 1 0']
    assert not trace.controller._touch_held
    assert any(line.startswith('PlayCover trace input_stop_requested ') for line in caplog.messages)
    assert any(line.startswith('PlayCover trace release_result ') and "outcome='returned'" in line
               for line in caplog.messages)


def test_playcover_trace_records_real_matches_hud_and_timed_holds(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    trace.battle.ctx.is_playcover_touch_ui = True
    op = editor(trace, entry=[Step('basic', 2.0), Step('special', 2.0), Step('switch_next')])
    pipe = Pipe(trace, monkeypatch)
    context = trace.battle.agent_context
    monkeypatch.setattr(context, '_normalize_playcover_hud', lambda screen: screen)
    monkeypatch.setattr(context, '_check_agent_interval', 0)
    image = np.zeros((16, 16, 3), dtype=np.uint8)

    def observe(slot: int, voidflare: int | None, windbloom: int | None) -> None:
        now = time.time()
        agents = [(AGENTS[name], None) for name in TEAM[slot:] + TEAM[:slot]]
        gauges = [
            StateRecord(name, now, value) for name, value in (
                ('蕾米埃尔-虚曜', voidflare), ('维琳娜-风华', windbloom),
            ) if value is not None
        ]
        monkeypatch.setattr(context, '_check_agent_in_parallel', lambda _: agents)
        monkeypatch.setattr(
            context, '_check_all_agent_state', lambda *_: ([], [], [], gauges),
        )
        context.check_agent_related(image, now)

    observe(0, 3, None)
    observe(0, 3, None)
    now = time.time()
    info = op.normal_scene.match_execution(now)
    assert info is not None and 'remielle' in info.expr_display
    op._input_token = op._input_admission.start()
    assert op._input_token is not None
    with op._task_lock:
        battle = op._start_task(info, id(op.normal_scene), now)
    assert battle.result(timeout=8)

    observe(1, 0, 92)
    assert switch(trace, NEXT).run_async().result(timeout=3)
    observe(2, None, 95)
    fan = trace.battle.atomic_op_factory.get_atomic_op(
        OperationDef({'op_name': BASIC, 'way': '按下', 'press': 2.5}),
    )
    assert OperationExecutor([fan], time.time()).run_async().result(timeout=5)

    assert pipe.writes == [
        'press 1 0', 'release 1 0', 'press 1 0', 'release 1 0',
        'click 1 100', 'click 1 100', 'press 1 0', 'release 1 0',
    ]
    messages = caplog.messages
    hud = [line for line in messages if line.startswith('PlayCover trace hud_observed ')]
    assert len(hud) == 3
    assert "front='remielle'" in hud[0] and 'voidflare=3 windbloom=None' in hud[0]
    assert "front='phoenix'" in hud[1] and 'voidflare=0 windbloom=92' in hud[1]
    assert "front='velina'" in hud[2] and 'voidflare=None windbloom=95' in hud[2]
    assert "reserves=('velina', 'remielle')" in hud[1]
    rules = [line for line in messages if line.startswith('PlayCover trace rule_matched ')]
    assert len(rules) == 1 and 'display_hud=' in rules[0] and 'operations=' in rules[0]

    requests = [line for line in messages if line.startswith('PlayCover trace input_request ')
                and "mode='press'" in line]
    presses = [line for line in messages if line.startswith('PlayCover trace press_result ')]
    releases = [line for line in messages if line.startswith('PlayCover trace release_result ')]
    assert len(requests) == len(presses) == len(releases) == 3
    for requested, pressed, released, duration in zip(
        requests, presses, releases, (2.0, 2.0, 2.5), strict=True,
    ):
        token = requested.split()[3]
        assert token.startswith('input_id=') and token in pressed and token in released
        assert requested.endswith(f'hold_seconds={duration}')
        assert 'pressed=True' in pressed and 'submitted_at=None' not in pressed
        assert float(released.split(' held_seconds=')[1]) >= duration - 0.02
    assert sum(line.startswith('PlayCover trace next_result ') for line in messages) == 2


def test_trace_reports_release_failure(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    pipe = Pipe(trace, monkeypatch)

    def reject_release() -> None:
        pipe.response = 'ERROR release rejected'

    def accept_press() -> None:
        pipe.on_ack = reject_release

    pipe.on_ack = accept_press
    hold = trace.battle.atomic_op_factory.get_atomic_op(
        OperationDef({'op_name': BASIC, 'way': '按下', 'press': 0.01}),
    )
    future = OperationExecutor([hold], time.time()).run_async()
    assert future.exception(timeout=3) is not None
    assert pipe.writes == ['press 1 0', 'release 1 0']
    assert any(line.startswith('PlayCover trace release_result ') and "outcome='failed'" in line
               for line in caplog.messages)


def test_ack_after_a_session_reset_cannot_commit_the_old_switch(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv('OD_PLAYCOVER_TRACE', raising=False)
    op = editor(trace)
    initial = frame(trace)
    pipe = Pipe(trace, monkeypatch)
    service = op.state_record_service

    def reset_session() -> None:
        with service.session_lock:
            service.started_at = time.time()

    pipe.on_ack = reset_session
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert pipe.writes == ['click 1 100']
    unchanged(trace, initial)
    assert service.last_touch_at == -1
    assert not any(line.startswith('PlayCover trace ') for line in caplog.messages)


def test_ordered_suffix_does_not_reuse_a_previous_switch_observation(
    trace: Trace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = editor(trace, entry=[
        Step('switch_next'), Step('special', condition='special_ready'),
        Step('switch_next'), Step('special', condition='special_ready'), Step('basic'),
    ])
    frame(trace)
    pipe = Pipe(trace, monkeypatch)
    pipe.on_ack = lambda: frame(trace, 1)
    assert match(op, 'remielle').run_async().result(timeout=3)
    positions = trace.controller.TOUCH_BUTTON_POS
    assert pipe.positions == [
        positions['switch_next'].tuple(), positions['special_attack'].tuple(),
        positions['switch_next'].tuple(), trace.controller.TOUCH_NORMAL_ATTACK.tuple(),
    ]
    assert op.normal_scene.match_execution(time.time()) is None
    assert op.state_record_service.get_state_recorder(READY).last_record_time < 1


def test_cancelled_ordered_suffix_sends_no_later_actions(
    trace: Trace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = editor(trace, entry=[
        Step('switch_next'), Step('special', condition='special_ready'), Step('basic'),
    ])
    initial = frame(trace)
    pipe = Pipe(trace, monkeypatch)
    entered = pipe.block_command(monkeypatch)
    run = match(op, 'remielle')
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pipe.mouse._lock:
            task = run.run_async()
            assert entered.wait(2)
            with run._op_lock:
                worker = run._worker
                dispatch = run._current_op._dispatch
            stop = pool.submit(run.stop)
            assert dispatch.cancelled.wait(2)
        assert not stop.result(timeout=2)
        worker.result(timeout=2)
    assert not task.result(timeout=2)
    assert not pipe.writes
    unchanged(trace, initial)


def test_post_submission_team_observation_survives_ack_and_stale_batch(
    trace: Trace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = editor(trace)
    initial = frame(trace)
    context = trace.battle.agent_context
    late = context._get_agent_state_records(initial)
    pipe = Pipe(trace, monkeypatch)
    service = op.state_record_service
    names = [f'前台-{TEAM[1]}', f'后台-1-{TEAM[2]}', f'后台-2-{TEAM[0]}',
             READY, BattleStateEnum.STATUS_OBSERVED_HUD.value]
    observed: list[float] = []

    def on_ack() -> None:
        observed.append(frame(trace, 1))
        assert all(service.get_state_recorder(name).last_record_time == observed[0] for name in names)

    pipe.on_ack = on_ack
    assert match(op, 'remielle').run_async().result(timeout=3)
    assert observed[0] > service.last_touch_at
    service.batch_update_states(late)
    assert all(service.get_state_recorder(name).last_record_time == observed[0] for name in names)
    match(op, 'phoenix')


def test_hud_publication_racing_switch_snapshot_remains_current(
    trace: Trace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = editor(trace)
    frame(trace)
    pipe = Pipe(trace, monkeypatch)
    context = trace.battle.agent_context
    team = context.team_info
    snapshot_taken, resume, team_updated = Event(), Event(), Event()
    finish = context.finish_next_input
    update = team.update_agent_list

    def pause_after_snapshot(*args: object, **kwargs: object) -> list[StateRecord]:
        records = finish(*args, **kwargs)
        snapshot_taken.set()
        assert resume.wait(3)
        return records

    def signal_update(*args: object, **kwargs: object) -> bool:
        result = update(*args, **kwargs)
        team_updated.set()
        return result

    monkeypatch.setattr(context, 'finish_next_input', pause_after_snapshot)
    monkeypatch.setattr(team, 'update_agent_list', signal_update)
    with ThreadPoolExecutor(max_workers=1) as pool:
        switch_future = match(op, 'remielle').run_async()
        try:
            assert snapshot_taken.wait(3)
            observation = pool.submit(frame, trace, 1)
            assert team_updated.wait(3)
            assert not observation.done()
        finally:
            resume.set()
        assert switch_future.result(timeout=3)
        captured = observation.result(timeout=3)
    service = op.state_record_service
    assert captured > service.last_touch_at
    for name in (f'前台-{TEAM[1]}', f'后台-1-{TEAM[2]}', f'后台-2-{TEAM[0]}',
                 READY, BattleStateEnum.STATUS_OBSERVED_HUD.value):
        assert service.get_state_recorder(name).last_record_time == captured
    assert len(pipe.writes) == 1
    match(op, 'phoenix')


@pytest.mark.parametrize('wrong_slot', [0, 2])
def test_post_submission_wrong_front_cannot_admit_ordered_special(
    trace: Trace, monkeypatch: pytest.MonkeyPatch, wrong_slot: int,
) -> None:
    op = editor(trace, entry=[
        Step('switch_next'), Step('special', condition='special_ready'), Step('basic'),
    ])
    frame(trace)
    pipe = Pipe(trace, monkeypatch)
    observed: list[float] = []
    pipe.on_ack = lambda: observed.append(frame(trace, wrong_slot))
    assert match(op, 'remielle').run_async().result(timeout=3)
    positions = trace.controller.TOUCH_BUTTON_POS
    assert pipe.positions == [positions['switch_next'].tuple(), trace.controller.TOUCH_NORMAL_ATTACK.tuple()]
    service = op.state_record_service
    assert service.get_state_recorder(f'前台-{TEAM[wrong_slot]}').last_record_time == observed[0]
    assert service.get_state_recorder(BattleStateEnum.STATUS_OBSERVED_HUD.value).last_record_time == observed[0]
    match(op, ['remielle', 'phoenix', 'velina'][wrong_slot])


def test_superseded_post_submission_frame_cannot_restore_old_team(
    trace: Trace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = editor(trace)
    frame(trace)
    context = trace.battle.agent_context
    service = op.state_record_service
    pipe = Pipe(trace, monkeypatch)
    latest: list[float] = []

    def on_ack() -> None:
        first = frame(trace, 1)
        delayed = context._get_agent_state_records(first)
        latest.append(frame(trace, 2))
        service.batch_update_states(delayed)

    pipe.on_ack = on_ack
    assert match(op, 'remielle').run_async().result(timeout=3)
    for state in (f'前台-{TEAM[2]}', f'后台-1-{TEAM[0]}', f'后台-2-{TEAM[1]}', READY,
                  BattleStateEnum.STATUS_OBSERVED_HUD.value):
        assert service.get_state_recorder(state).last_record_time == latest[0]
    assert service.get_state_recorder(f'前台-{TEAM[1]}').last_record_time < 1
    match(op, 'velina')


def test_unpublished_post_submission_hud_does_not_preserve_old_readiness(
    trace: Trace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = editor(trace)
    frame(trace)
    pipe = Pipe(trace, monkeypatch)
    service = op.state_record_service
    pending, publish = Event(), Event()
    batch = service.batch_update_states

    def pause_detector(records: list[StateRecord]) -> None:
        if current_thread().name.startswith('hud-publish'):
            pending.set()
            assert publish.wait(3)
        batch(records)

    monkeypatch.setattr(service, 'batch_update_states', pause_detector)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='hud-publish') as pool:
        observations = []

        def on_ack() -> None:
            observations.append(pool.submit(frame, trace, 1))
            assert pending.wait(3)

        pipe.on_ack = on_ack
        try:
            assert match(op, 'remielle').run_async().result(timeout=3)
            for state in (READY, BattleStateEnum.STATUS_OBSERVED_HUD.value, f'后台-1-{TEAM[2]}'):
                assert service.get_state_recorder(state).last_record_time < 1
        finally:
            publish.set()
        captured = observations[0].result(timeout=3)
    assert captured > service.last_touch_at
    for state in (READY, BattleStateEnum.STATUS_OBSERVED_HUD.value, f'后台-1-{TEAM[2]}'):
        assert service.get_state_recorder(state).last_record_time == captured
    match(op, 'phoenix')
