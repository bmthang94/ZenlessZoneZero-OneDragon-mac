"""Check session and switch boundaries using the native scheduler without device input."""

from __future__ import annotations

import time
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import yaml

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.capabilities import (
    CONDITIONS,
    ComboStep,
)
from zzz_od.application.battle_assistant.combo_editor.model import Rule, Step
from zzz_od.application.battle_assistant.combo_editor.rules import compile_rules
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.game_data.agent import AgentEnum

if TYPE_CHECKING:
    from collections.abc import Iterator

    from zzz_od.context.zzz_context import ZContext

TEAM = ('remielle', 'velina')
AGENTS = {entry.value.agent_id: entry.value for entry in AgentEnum}
CHAIN = '按键可用-连携技'


class Session:
    def __init__(self, root: Path) -> None:
        self.folder = root / 'config/auto_battle'
        self.folder.mkdir(parents=True)
        ctx = SimpleNamespace()
        self.battle = AutoBattleContext(cast('ZContext', ctx))
        ctx.auto_battle_context = self.battle
        self.battle.start_context_async = lambda: None
        self.battle.dodge_context.init_battle_dodge_context = lambda: None
        self.battle.auto_ultimate_enabled = False
        self.calls: list[str] = []
        self.done = Event()
        self.switched = Event()
        self.battle.special_attack = lambda **_: self.calls.append('special')
        self.battle.normal_attack = self.basic
        self.battle._release_keys = lambda: None
        ctx.debug_trace_bus = SimpleNamespace(enabled=False)
        ctx.controller = SimpleNamespace(switch_next=self.switch)

    def basic(self, **_: Any) -> None:
        self.calls.append('basic')
        self.done.set()

    def switch(self, **_: Any) -> None:
        self.calls.append('switch')
        self.switched.set()

    def load(
        self, steps: list[Step], trigger: bool = False, front: str = 'remielle'
    ) -> AutoBattleOperator:
        preset = compile_rules(TEAM, {'Combo': steps}, [Rule(front, 'Combo')])
        if trigger:
            preset['scenes'][0]['triggers'] = [CHAIN]
        (self.folder / 'Session.yml').write_text(
            yaml.safe_dump(preset), encoding='utf-8'
        )
        op = AutoBattleOperator(self.battle, 'auto_battle', 'Session')
        op.init()
        self.battle.auto_op = op
        return op

    def observe(
        self, front: str, ready: str | None, timestamp: float | None = None
    ) -> bool:
        when = time.time() if timestamp is None else timestamp
        order = TEAM if front == TEAM[0] else TEAM[::-1]
        agents = [(AGENTS[name], None) for name in order]
        values = [int(name == ready) for name in order]
        context = self.battle.agent_context
        if not context.team_info.update_agent_list(
            agents, [0, 0], values, values, when
        ):
            return False
        self.battle.state_record_service.batch_update_states(
            context._get_agent_state_records(when)
        )
        return True

    def trigger(self) -> None:
        self.battle.state_record_service.update_state(StateRecord(CHAIN, time.time()))


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    runtime = Session(tmp_path)
    yield runtime
    if runtime.battle.auto_op is not None:
        runtime.battle.auto_op.dispose()


@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('leading', [False, True])
def test_first_normal_match_is_reset_before_launch(
    session: Session, resume: bool, leading: bool
) -> None:
    guard = Step('special', condition='special_ready')
    op = session.load([guard, Step('basic')] if leading else [Step('basic'), guard])
    battle = session.battle
    session.observe('remielle', 'remielle', time.time() - 0.1)
    matched = Event()
    first = []
    match = op.normal_scene.match_execution

    def capture(now: float) -> Any:
        result = match(now)
        if not matched.is_set():
            first.append(result)
            matched.set()
        return result

    def on_start() -> None:
        assert matched.wait(2)
        session.observe('remielle', 'remielle')

    op.normal_scene.match_execution = capture
    battle.start_context_async = on_start
    launch = battle.resume_auto_battle if resume else battle.start_auto_battle
    launch()
    assert first == [None]
    assert session.done.wait(2)
    ready = battle.state_record_service.get_state_recorder(CONDITIONS['special_ready'])
    observed = ready.last_record_time
    assert observed > 0
    launch()
    assert ready.last_record_time == observed


@pytest.mark.parametrize('condition', ['special_ready', 'ultimate_ready'])
@pytest.mark.parametrize('trigger', [False, True])
@pytest.mark.parametrize('signal', ['missing', 'expired', 'wrong', 'delayed', 'fresh'])
def test_switch_guard_requires_new_observed_target(
    session: Session, condition: str, trigger: bool, signal: str
) -> None:
    step = ComboStep(
        'special', condition=condition, on_false='wait', timeout_seconds=0.3
    )
    session.load([Step('switch_next'), step, Step('basic')], trigger=trigger)
    battle = session.battle
    if signal == 'expired':
        session.observe('remielle', 'velina', time.time() - 30)
    battle.resume_auto_battle()
    if signal == 'expired':
        battle.state_record_service.update_state(
            StateRecord('前台-蕾米埃尔', time.time())
        )
    else:
        session.observe('remielle', 'velina')
    if trigger:
        session.trigger()
    assert session.switched.wait(2)
    if signal == 'wrong':
        session.observe('remielle', 'remielle')
    elif signal == 'delayed':
        assert not session.observe('velina', 'velina', time.time() - 0.5)
    elif signal == 'fresh':
        session.observe('velina', 'velina')
    assert session.done.wait(2)
    assert session.calls == (
        ['switch', 'special', 'basic'] if signal == 'fresh' else ['switch', 'basic']
    )


@pytest.mark.parametrize('condition', ['special_ready', 'ultimate_ready'])
@pytest.mark.parametrize('fresh', [False, True])
def test_prediction_keeps_front_but_cannot_satisfy_leading_guard(
    session: Session, condition: str, fresh: bool
) -> None:
    session.load(
        [Step('special', condition=condition), Step('basic')],
        trigger=True,
        front='velina',
    )
    battle = session.battle
    battle.resume_auto_battle()
    session.observe('remielle', 'velina')
    battle.agent_context.switch_prev_agent(time.time())
    if fresh:
        session.observe('velina', 'velina')
    session.trigger()
    assert session.done.wait(2)
    assert session.calls == (['special', 'basic'] if fresh else ['basic'])


@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('leading', [False, True])
def test_first_trigger_rejects_delayed_previous_run_and_keeps_new_observation(
    session: Session, resume: bool, leading: bool
) -> None:
    guard = Step('special', condition='ultimate_ready')
    steps = (
        [guard, Step('basic')]
        if leading
        else [Step('wait', seconds=0.01), guard, Step('basic')]
    )
    session.load(steps, trigger=True)
    battle = session.battle
    old = time.time()
    session.observe('remielle', 'remielle', old)
    stale = battle.agent_context._get_agent_state_records(old)
    service = battle.state_record_service

    def on_start() -> None:
        service.batch_update_states(stale)
        assert service.get_state_recorder('前台-蕾米埃尔').last_record_time == -1
        assert (
            service.get_state_recorder(CONDITIONS['ultimate_ready']).last_record_time
            == -1
        )
        assert session.observe('remielle', 'remielle')
        session.trigger()

    battle.start_context_async = on_start
    launch = battle.resume_auto_battle if resume else battle.start_auto_battle
    launch()
    assert session.done.wait(2)
    assert session.calls == ['special', 'basic']


def test_observation_during_reset_survives_first_wrapped_guard(
    session: Session,
) -> None:
    session.load([Step('special', condition='special_ready')], trigger=True)
    battle = session.battle
    clear = battle.clear_all_states
    captured = Event()

    def publish() -> None:
        when = time.time()
        captured.set()
        session.observe('remielle', 'remielle', when)

    writer = Thread(target=publish)

    def during_reset() -> None:
        writer.start()
        assert captured.wait(2)
        clear()

    battle.clear_all_states = during_reset
    battle.special_attack = lambda **_: session.done.set()
    battle.resume_auto_battle()
    writer.join(timeout=2)
    assert not writer.is_alive()
    session.trigger()
    assert session.done.wait(2)


def test_late_publication_cannot_restore_previous_front_or_buttons(
    session: Session,
) -> None:
    battle = session.battle
    session.load([Step('basic')], trigger=True)
    battle.resume_auto_battle()
    old = time.time()
    assert session.observe('remielle', 'remielle', old)
    delayed = battle.agent_context._get_agent_state_records(old)
    battle.agent_context.switch_next_agent(time.time())
    service = battle.state_record_service
    service.batch_update_states(delayed)
    assert service.get_state_recorder('前台-维琳娜').last_record_time > 0
    for state in ('special_ready', 'ultimate_ready'):
        assert service.get_state_recorder(CONDITIONS[state]).last_record_time <= 0


def test_unknown_front_cannot_report_ready_buttons(session: Session) -> None:
    context = session.battle.agent_context
    when = time.time()
    assert context.team_info.update_agent_list(
        [(None, None), (AGENTS['velina'], None)], [0, 0], [1, 1], [1, 1], when
    )
    records = context._get_agent_state_records(when)
    buttons = {CONDITIONS['special_ready'], CONDITIONS['ultimate_ready']}
    assert {record.state_name for record in records if record.is_clear} >= buttons
    assert not any(record.state_name == '自定义-终结技被强制释放' for record in records)


@pytest.mark.parametrize('action', ['switch_next', 'switch_prev', 'switch:velina'])
@pytest.mark.parametrize('observed', ['remielle', 'velina'])
def test_frame_during_switch_input_is_checked_against_requested_front(
    session: Session, action: str, observed: str
) -> None:
    battle = session.battle

    def intercept(**_: Any) -> None:
        session.calls.append('switch')
        assert session.observe(observed, observed)

    battle.ctx.controller = SimpleNamespace(
        switch_next=intercept, switch_prev=intercept
    )
    session.load(
        [Step(action), Step('special', condition='special_ready'), Step('basic')],
        trigger=True,
    )
    battle.resume_auto_battle()
    session.observe('remielle', 'velina')
    session.trigger()
    assert session.done.wait(2)
    assert session.calls == (
        ['switch', 'special', 'basic'] if observed == 'velina' else ['switch', 'basic']
    )


@pytest.mark.parametrize('observed', ['remielle', 'velina'])
def test_leaf_matched_on_prediction_requires_the_same_observed_front(
    session: Session, observed: str
) -> None:
    battle = session.battle

    def basic(**_: Any) -> None:
        session.calls.append('basic')
        if len(session.calls) == 1:
            assert session.observe(observed, observed)
        else:
            session.done.set()

    battle.normal_attack = basic
    session.load(
        [Step('basic'), Step('special', condition='special_ready'), Step('basic')],
        trigger=True,
        front='velina',
    )

    battle.resume_auto_battle()
    session.observe('remielle', 'velina')
    battle.agent_context.switch_next_agent(time.time())
    session.trigger()
    assert session.done.wait(2)
    assert session.calls == (
        ['basic', 'special', 'basic'] if observed == 'velina' else ['basic', 'basic']
    )
