"""Exercise touch switches through the real Mac command lock and an intercepted pipe."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace
from typing import TYPE_CHECKING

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
from test_combo_touch import ASSIST, BASIC, NEXT, PROMPT, SWITCH, TEAM, Trace
from test_combo_touch_cancel import TARGET, Gate, prepare_mouse

from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.controller import macos_vhid, pc_controller_base
from one_dragon.base.controller.macos_vhid import MacVirtualHIDMouse
from zzz_od.application.battle_assistant.combo_editor.model import Step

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
        # Never launch the native client. Exercise its real locking and protocol.
        self.mouse = object.__new__(MacVirtualHIDMouse)
        self.mouse._process = SimpleNamespace(poll=lambda: None, stdin=self)
        self.mouse._lock = Lock()
        patch.setattr(self.mouse, 'nudge_cursor', lambda: None)
        patch.setattr(self.mouse, '_read_line', self.read)
        patch.setattr(controller, '_get_mac_virtual_hid_mouse', lambda: self.mouse)

    def write(self, line: str) -> None:
        self.writes.append(line.strip())
        self.positions.append(pc_controller_base.pyautogui.position().tuple())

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
        captured = frame(trace, 1)
    assert service.get_state_recorder(READY).last_record_time == captured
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


@pytest.mark.parametrize('response', ['ERROR rejected', 'timeout'])
def test_unacknowledged_write_does_not_commit_the_switch(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    response: str,
) -> None:
    op = editor(trace)
    initial = frame(trace)
    pipe = Pipe(trace, monkeypatch)
    pipe.response = response
    assert match(op, 'remielle').run_async().result(timeout=2)
    unchanged(trace, initial)
    assert op.state_record_service.last_touch_at == -1
    pipe.response = 'OK'
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert pipe.writes == ['click 1 100'] * 2
    assert op.normal_scene.match_execution(time.time()) is None


@pytest.mark.parametrize('hold', [False, True])
def test_cancel_while_waiting_for_the_command_lock(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
    hold: bool,
) -> None:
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
    unchanged(trace, initial)
    assert not trace.controller._touch_held
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert pipe.writes == ['click 1 100']


def test_consecutive_switches_keep_separate_submission_times(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = editor(trace, entry=[Step('switch_next'), Step('switch_next')])
    frame(trace)
    pipe = Pipe(trace, monkeypatch)
    observed: list[float] = []

    def after_first_write() -> None:
        observed.append(frame(trace, 1))

    pipe.on_ack = after_first_write
    assert match(op, 'remielle').run_async().result(timeout=2)
    assert pipe.writes == ['click 1 100'] * 2
    assert op.state_record_service.last_touch_at > observed[0]
    assert op.normal_scene.match_execution(time.time()) is None
    frame(trace, 2)
    match(op, 'velina')


def test_stop_after_press_does_not_cancel_release(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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


def test_ack_after_a_session_reset_cannot_commit_the_old_switch(
    trace: Trace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
