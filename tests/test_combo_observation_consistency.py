"""Force a front change between real state writes, with all inputs intercepted."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from typing import TYPE_CHECKING

import pytest
from test_combo_observations import AGENTS, CHAIN, Session

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.capabilities import CONDITIONS
from zzz_od.application.battle_assistant.combo_editor.model import Step
from zzz_od.auto_battle.atomic_op.conditional_step import AtomicConditionalStep

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from one_dragon.base.conditional_operation.execution_info import ExecutionInfo
    from one_dragon.base.conditional_operation.scene import Scene


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    runtime = Session(tmp_path)
    runtime.battle.stop_context = lambda: None
    yield runtime
    if runtime.battle.auto_op is not None:
        runtime.battle.auto_op.dispose()


@contextmanager
def changing_front(session: Session, ready: bool) -> Iterator[None]:
    service = session.battle.state_record_service
    update = service._update_state_recorder
    paused, finish = Event(), Event()

    def publish(record: StateRecord) -> None:
        update(record)
        if record.state_name == '前台-' + AGENTS['velina'].agent_name:
            paused.set()
            assert finish.wait(3)

    with pytest.MonkeyPatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(service, '_update_state_recorder', publish)
        writer = pool.submit(session.observe, 'velina', 'velina' if ready else None)
        try:
            assert paused.wait(1)
            yield
        finally:
            finish.set()
            assert writer.result(timeout=1)


@pytest.mark.parametrize('trigger', [False, True])
@pytest.mark.parametrize('leading', [False, True])
@pytest.mark.parametrize('condition', ['special_ready', 'ultimate_ready'])
@pytest.mark.parametrize('ready', [False, True])
def test_front_change_never_matches_part_of_a_frame(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    trigger: bool,
    leading: bool,
    condition: str,
    ready: bool,
) -> None:
    steps = [Step('special', condition=condition), Step('basic')]
    if not leading:
        steps.insert(0, Step('wait', seconds=0.01))
    op = session.load(steps, trigger=trigger, front='velina')
    session.battle.resume_auto_battle()
    assert session.observe('remielle', None if ready else 'remielle')
    with changing_front(session, ready):
        if trigger:
            # The event was queued before publication and reaches admission now.
            op._trigger_scene(CHAIN)
        else:
            attempted = Event()
            match = op._match_scene
            decisions = []

            def capture(scene: Scene, now: float) -> tuple[ExecutionInfo | None, bool]:
                decision = match(scene, now)
                decisions.append(decision)
                attempted.set()
                return decision

            monkeypatch.setattr(op, '_match_scene', capture)
            assert attempted.wait(1)
            assert decisions[0] == (None, False)
        assert op.running_executor is None
        assert not session.calls

    if trigger:
        session.trigger()
    assert session.done.wait(1)
    assert session.calls == (['special', 'basic'] if ready else ['basic'])


@pytest.mark.parametrize(
    'condition', ['special_ready', 'ultimate_ready', 'quick_assist_prompt']
)
def test_guard_rechecks_after_setup_during_a_switch(
    session: Session, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    battle = session.battle
    session.load(
        [Step('wait', 0.01), Step('special', condition=condition), Step('basic')],
        trigger=True,
    )
    battle.resume_auto_battle()
    assert session.observe('remielle', 'remielle')
    if condition == 'quick_assist_prompt':
        battle.state_record_service.update_state(
            StateRecord(CONDITIONS[condition], time.time())
        )

    entered, proceed = Event(), Event()
    dispatch = AtomicConditionalStep._dispatch

    def pause(step: AtomicConditionalStep, deadline: float) -> bool:
        entered.set()
        assert proceed.wait(2)
        return dispatch(step, deadline)

    monkeypatch.setattr(AtomicConditionalStep, '_dispatch', pause)
    session.trigger()
    try:
        assert entered.wait(1)
        with changing_front(session, ready=False):
            proceed.set()
            assert session.done.wait(1)
            expected = (
                ['special', 'basic']
                if condition == 'quick_assist_prompt'
                else ['basic']
            )
            assert session.calls == expected
    finally:
        proceed.set()


def test_stop_during_publication_and_resume_with_a_fresh_frame(
    session: Session,
) -> None:
    battle = session.battle
    op = session.load(
        [Step('special', condition='special_ready'), Step('basic')],
        front='velina',
    )
    battle.resume_auto_battle()
    assert session.observe('remielle', 'remielle')
    with ThreadPoolExecutor(1) as pool:
        with changing_front(session, ready=True):
            pool.submit(battle.stop_auto_battle).result(timeout=1)
            assert not op.is_running
            restart = pool.submit(battle.resume_auto_battle)
        restart.result(timeout=1)
    assert not session.done.wait(0.05)
    assert session.observe('velina', 'velina')
    assert session.done.wait(1)
    assert session.calls == ['special', 'basic']


def test_frame_replaced_between_parent_and_child_discards_the_match(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = session.load(
        [Step('special', condition='special_ready'), Step('basic')], trigger=True
    )
    session.battle.resume_auto_battle()
    assert session.observe('remielle', None)
    front = op.trigger_2_scene[CHAIN].handlers[0].state_cal_tree
    check = front.in_time_range

    def change_after_front(now: float) -> bool:
        matched = check(now)
        assert matched
        assert session.observe('velina', 'velina')
        return matched

    with monkeypatch.context() as patch:
        patch.setattr(front, 'in_time_range', change_after_front)
        op._trigger_scene(CHAIN)
        assert op.running_executor is None
    assert session.observe('remielle', 'remielle')
    session.trigger()
    assert session.done.wait(1)
    assert session.calls == ['special', 'basic']


def test_failed_publication_stays_unavailable_until_a_complete_frame(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = session.load(
        [Step('special', condition='special_ready'), Step('basic')],
        trigger=True,
        front='velina',
    )
    session.battle.resume_auto_battle()
    assert session.observe('remielle', 'remielle')
    service = session.battle.state_record_service
    update = service._update_state_recorder

    def fail_on_readiness(record: StateRecord) -> None:
        if record.state_name == CONDITIONS['special_ready']:
            raise RuntimeError('Interrupted publication')
        update(record)

    with monkeypatch.context() as patch:
        patch.setattr(service, '_update_state_recorder', fail_on_readiness)
        with pytest.raises(RuntimeError, match='Interrupted publication'):
            session.observe('velina', None)
    op._trigger_scene(CHAIN)
    assert op.running_executor is None
    assert session.observe('velina', None)
    session.trigger()
    assert session.done.wait(1)
    assert session.calls == ['basic']


@pytest.mark.parametrize('leading', [False, True])
@pytest.mark.parametrize('expired', [False, True])
def test_new_front_without_a_fresh_signal_uses_only_the_suffix(
    session: Session, leading: bool, expired: bool
) -> None:
    steps = [Step('special', condition='ultimate_ready'), Step('basic')]
    if not leading:
        steps.insert(0, Step('wait', seconds=0.01))
    session.load(steps, trigger=True, front='velina')
    session.battle.resume_auto_battle()
    assert session.observe('remielle', None)
    assert session.observe('velina', None)
    if expired:
        recorder = session.battle.state_record_service.get_state_recorder(
            CONDITIONS['ultimate_ready']
        )
        recorder.update_state_record(
            StateRecord(recorder.state_name, time.time() - 1.1)
        )
    session.trigger()
    assert session.done.wait(1)
    assert session.calls == ['basic']


def test_direct_operator_restart_cannot_expose_an_abandoned_frame(
    session: Session,
) -> None:
    op = session.load(
        [Step('special', condition='special_ready'), Step('basic')],
        trigger=True,
        front='velina',
    )
    assert op.start_running_async()
    assert session.observe('remielle', 'remielle')
    with changing_front(session, ready=False):
        op.stop_running()
        assert op.start_running_async()
        op._trigger_scene(CHAIN)
        assert op.running_executor is None
    op._trigger_scene(CHAIN)
    assert op.running_executor is None
    assert session.observe('velina', 'velina')
    session.trigger()
    assert session.done.wait(1)
    assert session.calls == ['special', 'basic']
