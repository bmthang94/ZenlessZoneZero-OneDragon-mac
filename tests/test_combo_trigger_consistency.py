"""Exercise queued trigger admission during real team publication without device input."""

from __future__ import annotations

import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import yaml
from test_combo_observations import AGENTS, CHAIN, Session

from one_dragon.base.conditional_operation import operator, state_record_service
from one_dragon.base.conditional_operation.scene import Scene
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.model import Step
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

if TYPE_CHECKING:
    from collections.abc import Iterator

    from one_dragon.base.conditional_operation.execution_info import ExecutionInfo
    from one_dragon.base.conditional_operation.operator import _QueuedTrigger

FLASH = '闪避识别-红光'
FLAG = '自定义-红光闪避'


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    s = Session(tmp_path)
    s.battle.stop_context = lambda: None
    s.battle.dodge = lambda **_: s.calls.append('dodge')
    yield s
    if s.battle.auto_op is not None:
        s.battle.auto_op.dispose()


def load(s: Session, mode: str = 'editor') -> AutoBattleOperator:
    if mode == 'editor':
        op = s.load(
            [Step('special', condition='special_ready'), Step('basic')], trigger=True
        )
        validate_touch_preset(
            yaml.safe_load((s.folder / 'Session.yml').read_text(encoding='utf-8'))
        )
    else:
        folder, name, suffix = (
            ('auto_battle', '自动守护', 'merged')
            if mode == 'stock'
            else ('dodge', '闪避', 'sample')
        )
        source = Path('config') / folder / f'{name}.{suffix}.yml'
        target = s.folder.parent / folder / source.name
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(source, target)
        op = s.battle.auto_op = AutoBattleOperator(s.battle, folder, name)
        op.init()
        assert op.get_template_name() == name
    if mode == 'stock':
        # The stock idle leaf waits for 99 seconds. Start it before preemption
        # because AtomicWait clears an earlier stop at the start of execute().
        idle = op.normal_scene.handlers[-1].op_list[0]
        entered = Event()
        wait = idle._stop_event.wait

        def note_idle(timeout: float | None = None) -> bool:
            entered.set()
            return wait(timeout)

        idle._stop_event.wait = note_idle
    s.battle.resume_auto_battle()
    if mode == 'stock':
        assert entered.wait(1)
    assert s.observe('remielle', None)
    return op


@contextmanager
def overlap(
    s: Session,
    op: AutoBattleOperator,
    signal: str = CHAIN,
    *,
    front: str = 'remielle',
    ready: str | None = None,
) -> Iterator[StateRecord]:
    """Release the queued event just after the first front write."""
    service = s.battle.state_record_service
    trigger = op._trigger_scene
    update = service._update_state_recorder
    queued, admit, attempted = Event(), Event(), Event()
    written, finish = Event(), Event()

    def delay(name: str, token: _QueuedTrigger) -> None:
        if name == signal and not queued.is_set():
            queued.set()
            assert admit.wait(2)
        trigger(name, token)
        if name == signal:
            attempted.set()

    def pause(record: StateRecord) -> None:
        update(record)
        if record.state_name == '前台-' + AGENTS[front].agent_name:
            written.set()
            assert finish.wait(3)

    with pytest.MonkeyPatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(op, '_trigger_scene', delay)
        event = StateRecord(signal, time.time())
        service.update_state(event)
        try:
            assert queued.wait(1)
            patch.setattr(service, '_update_state_recorder', pause)
            writer = pool.submit(s.observe, front, ready)
            try:
                assert written.wait(1)
                admit.set()
                assert attempted.wait(1)
                yield event
            finally:
                finish.set()
            assert writer.result(timeout=1)
        finally:
            admit.set()


@pytest.mark.parametrize('mode', ['stock', 'editor', 'dodge'])
@pytest.mark.parametrize('paused', [False, True])
def test_one_event_runs_once_on_a_complete_frame(
    session: Session, mode: str, paused: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = load(session, mode)
    service = session.battle.state_record_service
    signal = CHAIN if mode == 'editor' else FLASH
    scene = op.trigger_2_scene[signal]
    flag = Event()
    update = service._update_state_recorder

    def watch(record: StateRecord) -> None:
        update(record)
        if record.state_name == FLAG and not record.is_clear:
            flag.set()

    monkeypatch.setattr(service, '_update_state_recorder', watch)
    if paused:
        with overlap(session, op, signal):
            if mode == 'dodge':
                assert id(scene) in op.last_trigger_time
            else:
                assert not flag.is_set() and not session.calls
                assert id(scene) not in op.last_trigger_time
    else:
        service.update_state(StateRecord(signal, time.time()))
    if mode == 'stock':
        assert flag.wait(1)
    else:
        assert session.done.wait(1)
        assert session.calls == (['dodge', 'basic'] if mode == 'dodge' else ['basic'])
    assert id(scene) in op.last_trigger_time


@pytest.fixture
def queues(monkeypatch: pytest.MonkeyPatch) -> Iterator[ThreadPoolExecutor]:
    # One FIFO worker makes draining state callbacks and their queued admissions deterministic.
    with ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(
            state_record_service, '_state_record_service_executor', pool
        )
        monkeypatch.setattr(operator, '_od_conditional_op_executor', pool)
        yield pool


def drain(pool: ThreadPoolExecutor) -> None:
    for _ in range(2):
        pool.submit(lambda: None).result(timeout=1)


@pytest.mark.parametrize(
    'reason', ['clear', 'superseded', 'expired', 'restart', 'cooldown', 'changed']
)
def test_obsolete_event_does_not_dispatch_or_revive(
    session: Session,
    queues: ThreadPoolExecutor,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = load(session)
    service = session.battle.state_record_service
    scene = op.trigger_2_scene[CHAIN]
    scene.interval_seconds = 0
    drain(queues)
    with overlap(
        session, op, front='velina' if reason == 'changed' else 'remielle'
    ) as event:
        if reason == 'clear':
            service._update_state_recorder(StateRecord(CHAIN, is_clear=True))
        if reason == 'superseded':
            service._update_state_recorder(StateRecord(CHAIN, event.trigger_time))
        if reason == 'expired':
            # The new front is still within its inclusive one-second window.
            now = session.battle.agent_context.team_info.observed_at + 1
            monkeypatch.setattr(operator, 'time', SimpleNamespace(time=lambda: now))
        if reason == 'restart':
            op.stop_running()
            assert op.start_running_async()
        if reason == 'cooldown':
            scene.interval_seconds = 1
            op.last_trigger_time[id(scene)] = time.time()

    drain(queues)
    assert op.running_executor is None and not session.calls
    scene.interval_seconds = 0
    monkeypatch.setattr(operator, 'time', time)
    assert session.observe('remielle', 'remielle')
    drain(queues)
    assert op.running_executor is None
    session.trigger()
    assert session.done.wait(1)
    assert session.calls == ['special', 'basic']


@pytest.mark.parametrize(
    'priority,interrupt,expected',
    [(2, False, False), (0, False, True), (2, True, True)],
)
def test_resumed_event_checks_the_active_priority_and_frame_interrupt(
    session: Session,
    queues: ThreadPoolExecutor,
    priority: int,
    interrupt: bool,
    expected: bool,
) -> None:
    op = load(session)
    drain(queues)
    active = '自定义-Active'
    op.trigger_2_scene[CHAIN].priority = 1
    scene = Scene(
        {
            'priority': priority,
            'triggers': [active],
            'handlers': [
                {
                    'interrupt_states': '[按键可用-特殊攻击]' if interrupt else None,
                    'operations': [{'op_name': '等待秒数', 'seconds': 2}],
                }
            ],
        }
    )
    scene.build(op.state_record_service.get_state_recorder, op.get_atomic_op)
    op.trigger_2_scene[active] = scene
    op._trigger_scene(active)
    previous = op.running_executor
    assert previous.running
    with overlap(session, op, ready='remielle'):
        assert previous.running
    drain(queues)
    if expected:
        assert session.done.wait(1)
        assert not previous.running and session.calls == ['special', 'basic']
    else:
        assert op.running_executor is previous and previous.running
        assert not session.calls


def test_complete_frame_between_reads_retries_once(
    session: Session, queues: ThreadPoolExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = load(session)
    drain(queues)
    scene = op.trigger_2_scene[CHAIN]
    scene.interval_seconds = 0
    match = scene.match_execution
    matches = []

    def publish_during_read(now: float) -> ExecutionInfo | None:
        result = match(now)
        matches.append(result)
        if len(matches) == 1:
            assert session.observe('remielle', 'remielle')
        return result

    monkeypatch.setattr(scene, 'match_execution', publish_during_read)
    session.trigger()
    assert session.done.wait(1)
    assert session.observe('remielle', None)
    drain(queues)
    assert len(matches) == 2 and session.calls == ['special', 'basic']


@pytest.mark.parametrize('replacement', ['clear', 'superseded', 'expired'])
def test_queued_event_already_obsolete_at_first_admission(
    session: Session,
    queues: ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    op = load(session)
    drain(queues)
    service = session.battle.state_record_service
    gate, resume = Event(), Event()
    trigger = op._trigger_scene

    def pause(name: str, token: _QueuedTrigger) -> None:
        gate.set()
        assert resume.wait(2)
        trigger(name, token)

    monkeypatch.setattr(op, '_trigger_scene', pause)
    when = time.time()
    service.update_state(StateRecord(CHAIN, when))
    try:
        assert gate.wait(1)
        assert session.observe('remielle', None)
        if replacement == 'expired':
            now = session.battle.agent_context.team_info.observed_at + 1
            monkeypatch.setattr(operator, 'time', SimpleNamespace(time=lambda: now))
        else:
            service._update_state_recorder(
                StateRecord(CHAIN, when, is_clear=replacement == 'clear')
            )
    finally:
        resume.set()
    drain(queues)
    assert op.running_executor is None and not session.calls


def test_clear_before_state_callback_cannot_start_an_obsolete_trigger(
    session: Session, queues: ThreadPoolExecutor
) -> None:
    op = load(session)
    drain(queues)
    resume = Event()
    queues.submit(resume.wait, 2)
    try:
        session.trigger()
        session.battle.state_record_service.update_state(
            StateRecord(CHAIN, is_clear=True)
        )
        assert session.observe('remielle', 'remielle')
    finally:
        resume.set()
    drain(queues)
    assert op.running_executor is None and not session.calls


def test_auto_guard_rechecks_its_short_flash_window(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = load(session, 'stock')
    trigger = op._trigger_scene
    checked = Event()

    def observe(name: str, token: _QueuedTrigger) -> None:
        trigger(name, token)
        if name == FLASH and token.deferred:
            checked.set()

    monkeypatch.setattr(op, '_trigger_scene', observe)
    with overlap(session, op, FLASH) as event:
        now = event.trigger_time + 0.31
        monkeypatch.setattr(
            operator, 'time', SimpleNamespace(time=lambda: now, sleep=time.sleep)
        )
    assert checked.wait(1)
    assert id(op.trigger_2_scene[FLASH]) not in op.last_trigger_time
    assert op.state_record_service.get_state_recorder(FLAG).last_record_time <= 0


def test_stable_miss_is_never_queued_for_a_later_front(
    session: Session, queues: ThreadPoolExecutor
) -> None:
    op = load(session)
    assert session.observe('velina', None)
    session.trigger()
    drain(queues)
    assert session.observe('remielle', 'remielle')
    drain(queues)
    assert op.running_executor is None and not session.calls


@pytest.mark.parametrize('leading', [False, True])
def test_normal_guard_after_a_seeded_observation(
    session: Session, leading: bool
) -> None:
    steps = [Step('special', condition='special_ready'), Step('basic')]
    if not leading:
        steps.insert(0, Step('wait', 0.01))
    op = session.load(steps)
    # Feed the first frame before admitting the first normal tick.
    original = op._normal_scene_loop
    seeded = Event()

    def run(token: Event) -> None:
        assert seeded.wait(2)
        original(token)

    op._normal_scene_loop = run
    session.battle.resume_auto_battle()
    try:
        assert session.observe('remielle', 'remielle')
    finally:
        seeded.set()
    assert session.done.wait(1)
    assert session.calls == ['special', 'basic']


def test_retry_already_queued_cannot_cross_a_battle_restart(
    session: Session, queues: ThreadPoolExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = load(session)
    drain(queues)
    trigger = op._trigger_scene
    retry, proceed = Event(), Event()

    def delay_retry(name: str, token: _QueuedTrigger) -> None:
        if token.deferred:
            retry.set()
            assert proceed.wait(2)
        trigger(name, token)

    monkeypatch.setattr(op, '_trigger_scene', delay_retry)
    with overlap(session, op):
        assert op.running_executor is None
    try:
        assert retry.wait(1)
        session.battle.stop_auto_battle()
        session.battle.resume_auto_battle()
        assert session.observe('remielle', 'remielle')
    finally:
        proceed.set()
    drain(queues)
    assert op.running_executor is None and not session.calls
    session.trigger()
    assert session.done.wait(1)
    assert session.calls == ['special', 'basic']
