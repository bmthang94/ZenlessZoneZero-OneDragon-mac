"""Check session and switch boundaries using the native scheduler without device input."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import yaml

from one_dragon.base.conditional_operation import operator, state_record_service
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.capabilities import (
    CONDITIONS,
    ComboStep,
)
from zzz_od.application.battle_assistant.combo_editor.model import Rule, Step
from zzz_od.application.battle_assistant.combo_editor.rules import compile_rules
from zzz_od.auto_battle import auto_battle_operator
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


@pytest.mark.parametrize('release_fails', [False, True])
@pytest.mark.parametrize('secondary', [None, 'audio', 'move_w'])
def test_stop_releases_each_input_once_even_on_failure(
    session: Session, secondary: str | None, release_fails: bool
) -> None:
    battle = session.battle
    del battle.normal_attack, battle.special_attack, battle._release_keys
    held = Event()
    events: list[str] = []
    release_error = RuntimeError('release failed')
    cleanup_error = RuntimeError('cleanup failed')

    def record(name: str) -> None:
        events.append(name)
        if release_fails and name == 'normal_attack':
            raise release_error
        if name == secondary:
            raise cleanup_error

    class Inputs:
        def __getattr__(self, name: str) -> Any:
            def attempt(press: bool, press_time: float | None, release: bool) -> None:
                if release:
                    record(name)
                else:
                    assert name == 'normal_attack' and press
                    events.append('hold')
                    held.set()

            return attempt

    battle.ctx.controller = Inputs()
    battle.dodge_context.stop_context = lambda: record('audio')
    op = session.load(
        [
            Step('wait', 0.01),
            Step('basic', 3, condition='special_ready'),
            Step('special'),
        ],
        trigger=True,
    )
    # Exercise immediate recovery independently of the native 0.5 s cooldown.
    op.trigger_2_scene[CHAIN].interval_seconds = 0
    battle.resume_auto_battle()
    assert session.observe('remielle', 'remielle')
    session.trigger()
    assert held.wait(2)
    drained = Event()
    with op._task_lock:
        executor = op.running_executor
        with executor._op_lock:
            assert executor._worker is not None
            executor._worker.add_done_callback(lambda _: drained.set())
    if release_fails or secondary:
        with pytest.raises((RuntimeError, ExceptionGroup)) as caught:
            battle.stop_auto_battle()
        if release_fails and secondary:
            assert isinstance(caught.value, ExceptionGroup)
            assert caught.value.exceptions == (release_error, cleanup_error)
        else:
            assert caught.value is (release_error if release_fails else cleanup_error)
    else:
        battle.stop_auto_battle()
    assert not op.is_running and op.running_executor_cnt.get() == 0
    assert events[:3] == ['hold', 'normal_attack', 'audio']
    assert events[-1] == 'chain_right'
    assert len(events) == len(set(events)) == 17

    # A prior failure must not leave the context marked as stopping.
    if release_fails or secondary:
        release_fails, secondary = False, None
        events.clear()
        held.clear()
        assert drained.wait(2)
        battle.start_auto_battle()
        assert session.observe('remielle', 'remielle')
        session.trigger()
        assert held.wait(2)
        battle.stop_auto_battle()
        assert events[:3] == ['hold', 'normal_attack', 'audio']
        assert len(events) == len(set(events)) == 17


@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('trigger', [False, True])
def test_rejected_periodic_submission_never_enables_dispatch(
    session: Session, monkeypatch: pytest.MonkeyPatch, resume: bool, trigger: bool
) -> None:
    battle = session.battle
    op = session.load([Step('basic')], trigger=trigger)
    launch = battle.resume_auto_battle if resume else battle.start_auto_battle
    starts: list[str] = []
    battle.start_context_async = lambda: starts.append('audio')
    rejected = ThreadPoolExecutor(max_workers=1)
    rejected.shutdown()
    with monkeypatch.context() as patch:
        patch.setattr(auto_battle_operator, '_auto_battle_operator_executor', rejected)
        with pytest.raises(RuntimeError, match='shutdown'):
            launch()
    assert not op.is_running
    assert op.running_executor_cnt.get() == 0
    assert not starts
    session.observe('remielle', None)
    if trigger:
        op._trigger_scene(CHAIN)
    assert not session.done.wait(0.05)

    launch()
    launch()
    assert not op.start_running_async()
    assert starts == ['audio']
    assert op.is_running
    session.observe('remielle', None)
    if trigger:
        session.trigger()
    assert session.done.wait(2)
    assert session.calls == ['basic']


@pytest.mark.parametrize('reject', [False, True])
def test_delayed_periodic_submission_cannot_replace_or_stop_a_new_run(
    session: Session, monkeypatch: pytest.MonkeyPatch, reject: bool
) -> None:
    op = session.load([Step('basic')], trigger=True)
    assert session.observe('remielle', None)
    entered, finish = Event(), Event()
    pool = auto_battle_operator._auto_battle_operator_executor
    periodic_calls: list[int] = []
    ran = Event()

    def periodic(generation: int) -> None:
        periodic_calls.append(generation)
        ran.set()

    op.operate_periodically = periodic

    def delayed_submit(*args: Any) -> Any:
        entered.set()
        assert finish.wait(2)
        if reject:
            raise RuntimeError('periodic rejected')
        return pool.submit(*args)

    with ThreadPoolExecutor(max_workers=1) as caller:
        try:
            with monkeypatch.context() as patch:
                patch.setattr(
                    auto_battle_operator,
                    '_auto_battle_operator_executor',
                    SimpleNamespace(submit=delayed_submit),
                )
                old = caller.submit(op.start_running_async)
                assert entered.wait(1)

            assert not op.start_running_async()
            op._trigger_scene(CHAIN)
            assert not session.done.wait(0.05)
            op.stop_running()
            assert op.start_running_async()
            current = op._periodic_generation
        finally:
            finish.set()
        if reject:
            with pytest.raises(RuntimeError, match='periodic rejected'):
                old.result(timeout=1)
        else:
            assert old.result(timeout=1) is False
    assert op.is_running and op._periodic_generation == current
    session.trigger()
    assert session.done.wait(1)
    assert session.calls == ['basic']
    assert ran.wait(1) and periodic_calls == [current]


def test_normal_scheduler_rejection_releases_periodic_worker(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = session.load([Step('basic')])
    periodic_calls: list[int] = []
    op.operate_periodically = periodic_calls.append
    closed = ThreadPoolExecutor(max_workers=1)
    closed.shutdown()
    with ThreadPoolExecutor(max_workers=1) as periodic:
        monkeypatch.setattr(
            auto_battle_operator, '_auto_battle_operator_executor', periodic
        )
        with monkeypatch.context() as patch:
            patch.setattr(operator, '_od_conditional_op_executor', closed)
            with pytest.raises(RuntimeError, match='shutdown'):
                op.start_running_async()
        periodic.submit(lambda: None).result(timeout=1)
        assert not periodic_calls and not op.is_running
        assert op.start_running_async()
        periodic.submit(lambda: None).result(timeout=1)
        assert periodic_calls == [op._periodic_generation]


def test_resume_and_duplicate_stop_during_context_cleanup(session: Session) -> None:
    battle = session.battle
    op = session.load([Step('basic')], trigger=True)
    entered, finish = Event(), Event()
    cleanups: list[str] = []

    def cleanup() -> None:
        cleanups.append('audio')
        if len(cleanups) == 1:
            entered.set()
            assert finish.wait(2)

    battle.stop_context = cleanup
    battle.start_auto_battle()
    with ThreadPoolExecutor(max_workers=1) as caller:
        stopped = caller.submit(battle.stop_auto_battle)
        try:
            assert entered.wait(1)
            battle.resume_auto_battle()
            assert not op.is_running
            battle.stop_auto_battle()
            assert cleanups == ['audio']
        finally:
            finish.set()
        stopped.result(timeout=1)
    battle.resume_auto_battle()
    assert op.is_running


@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('trigger', [False, True])
@pytest.mark.parametrize('real_cleanup', [False, True])
def test_stop_invalidates_launch_during_reset(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    resume: bool,
    trigger: bool,
    real_cleanup: bool,
) -> None:
    battle = session.battle
    del battle.normal_attack, battle.special_attack, battle._release_keys
    reset, proceed, audio_stopped = Event(), Event(), Event()
    audio: list[str] = []
    releases: list[str] = []

    class Inputs:
        def __getattr__(self, name: str) -> Any:
            def attempt(press: bool, press_time: float | None, release: bool) -> None:
                if release:
                    releases.append(name)
                else:
                    session.calls.append(name)
                    session.done.set()

            return attempt

    battle.ctx.controller = Inputs()
    op = session.load([Step('basic', condition='special_ready')], trigger=trigger)
    clear = battle.clear_all_states

    def pause_after_reset() -> None:
        clear()
        reset.set()
        assert proceed.wait(3)

    def stop_audio() -> None:
        audio.append('stop')
        audio_stopped.set()

    battle.clear_all_states = pause_after_reset
    battle.start_context_async = lambda: audio.append('start')
    battle.dodge_context.stop_context = stop_audio
    if not real_cleanup:
        # Let the entire stop finish before the paused launcher can proceed.
        battle.stop_context = stop_audio
    launch = battle.resume_auto_battle if resume else battle.start_auto_battle
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(launch)
        try:
            assert reset.wait(1)
            stopped = pool.submit(battle.stop_auto_battle)
            assert audio_stopped.wait(1)
            if not real_cleanup:
                stopped.result(timeout=1)
        finally:
            proceed.set()
        old.result(timeout=2)
        stopped.result(timeout=2)

    assert not op.is_running and op._run_stop.is_set()
    assert audio == ['stop']
    if real_cleanup:
        assert len(releases) == len(set(releases)) == 15
    with ThreadPoolExecutor(max_workers=1) as callbacks, monkeypatch.context() as patch:
        patch.setattr(state_record_service, '_state_record_service_executor', callbacks)
        patch.setattr(operator, '_od_conditional_op_executor', callbacks)
        assert session.observe('remielle', 'remielle')
        if trigger:
            session.trigger()
        # Drain the recorder callbacks followed by any triggers they queued.
        for _ in range(2):
            callbacks.submit(lambda: None).result(timeout=1)
    assert not session.calls and op.running_executor is None

    launch()
    launch()
    assert audio == ['stop', 'start']
    assert op.is_running
    assert session.observe('remielle', 'remielle')
    if trigger:
        session.trigger()
    assert session.done.wait(2)
    assert session.calls == ['normal_attack']


@pytest.mark.parametrize('before_reset', [True, False])
def test_stop_cancels_a_queued_launch_and_its_audio(
    session: Session, monkeypatch: pytest.MonkeyPatch, before_reset: bool
) -> None:
    battle = session.battle
    op = session.load([Step('basic')], trigger=True)
    service = battle.state_record_service
    original = service.session_lock
    paused, proceed = Event(), Event()
    audio: list[str] = []

    def pause() -> None:
        paused.set()
        assert proceed.wait(3)

    class PauseAtSessionBoundary:
        def __enter__(self) -> None:
            service.session_lock = original
            if before_reset:
                pause()
            assert original.acquire(timeout=1)

        def __exit__(self, *_: object) -> None:
            original.release()
            if not before_reset:
                pause()

    service.session_lock = PauseAtSessionBoundary()
    battle.start_context_async = lambda: audio.append('start')
    battle.stop_context = lambda: audio.append('stop')
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(battle.resume_auto_battle)
        try:
            assert paused.wait(1)
            assert op.is_running is not before_reset
            stale_callback = op.batch_update_states
            pool.submit(battle.stop_auto_battle).result(timeout=1)
            assert not op.is_running
            if not before_reset:
                # The old launcher must not start audio for this newer run.
                pool.submit(battle.start_auto_battle).result(timeout=1)
                assert op.is_running
        finally:
            proceed.set()
        old.result(timeout=1)
    if before_reset:
        assert not op.is_running and audio == ['stop']
        battle.start_auto_battle()
    assert audio == ['stop', 'start']
    assert session.observe('remielle', None)
    with ThreadPoolExecutor(max_workers=1) as callbacks, monkeypatch.context() as patch:
        patch.setattr(operator, '_od_conditional_op_executor', callbacks)
        stale_callback([StateRecord(CHAIN, time.time())])
        callbacks.submit(lambda: None).result(timeout=1)
    assert op.running_executor is None
    session.trigger()
    assert session.done.wait(2)
    assert session.calls == ['basic']


def test_new_operator_cannot_start_while_old_input_is_owned(session: Session) -> None:
    battle = session.battle
    first = session.load([Step('basic')])
    assert first.start_running_async()
    token = first._input_token
    lease = battle.input_admission.acquire(token)
    assert lease is not None
    first.stop_running()
    second = session.load([Step('basic')])
    assert not second.start_running_async()
    lease.release()
    assert second.start_running_async()
    second.stop_running()


def test_refused_battle_start_does_not_reset_state(session: Session) -> None:
    battle = session.battle
    op = session.load([Step('basic')])
    assert op.start_running_async()
    token = op._input_token
    lease = battle.input_admission.acquire(token)
    assert lease is not None
    op.stop_running()
    resets: list[str] = []
    battle.init_battle_context = lambda: resets.append('reset')
    battle.start_auto_battle()
    assert not op.is_running
    assert not resets
    lease.release()


@pytest.mark.parametrize('pre_stopped', [False, True])
def test_new_operator_waits_for_owned_context_cleanup(session: Session, pre_stopped: bool) -> None:
    battle = session.battle
    first = session.load([Step('basic')])
    second = AutoBattleOperator(battle, 'auto_battle', 'Session')
    second.init()
    battle.start_auto_battle()
    assert first.is_running
    if pre_stopped:
        first.stop_running()
    entered, release = Event(), Event()

    def cleanup() -> None:
        entered.set()
        assert release.wait(3)

    battle.stop_context = cleanup
    worker = Thread(target=battle.stop_auto_battle)
    worker.start()
    try:
        assert entered.wait(2)
        assert not second.start_running_async()
        release.set()
        worker.join(3)
        assert not worker.is_alive()
        assert second.start_running_async()
    finally:
        release.set()
        worker.join(3)
        second.stop_running()
        second.dispose()


def test_duplicate_stop_does_not_repeat_owned_context_cleanup(session: Session) -> None:
    battle = session.battle
    op = session.load([Step('basic')])
    battle.start_auto_battle()
    assert op.is_running
    entered, release = Event(), Event()
    cleanups: list[str] = []

    def cleanup() -> None:
        cleanups.append('cleanup')
        entered.set()
        assert release.wait(3)

    battle.stop_context = cleanup
    worker = Thread(target=battle.stop_auto_battle)
    worker.start()
    try:
        assert entered.wait(2)
        battle.stop_auto_battle()
        assert cleanups == ['cleanup']
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive()
    battle.stop_auto_battle()
    assert cleanups == ['cleanup']


def test_stale_context_cleanup_cannot_touch_new_run(session: Session) -> None:
    battle = session.battle
    first = session.load([Step('basic')])
    second = AutoBattleOperator(battle, 'auto_battle', 'Session')
    second.init()
    assert first.start_running_async()
    first.stop_running()
    assert second.start_running_async()
    cleanups: list[str] = []
    battle.stop_context = lambda: cleanups.append('cleanup')
    try:
        with pytest.raises(RuntimeError, match='superseded'):
            battle.stop_auto_battle()
        assert second.is_running
        assert not cleanups
    finally:
        second.stop_running()
        second.dispose()


def test_cannot_replace_operator_while_old_input_drains(session: Session) -> None:
    battle = session.battle
    first = session.load([Step('basic')])
    assert first.start_running_async()
    token = first._input_token
    lease = battle.input_admission.acquire(token)
    assert lease is not None
    first.stop_running()
    try:
        with pytest.raises(RuntimeError, match='active or draining'):
            battle.init_auto_op('Other')
        assert battle.auto_op is first
    finally:
        lease.release()


def test_operator_load_excludes_concurrent_run_start(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    battle = session.battle
    first = session.load([Step('basic')])
    replacement = AutoBattleOperator(battle, 'auto_battle', 'Session')
    replacement.init()
    battle._op_cache['auto_battle-Session'] = replacement
    entered, release = Event(), Event()

    class Config:
        @property
        def use_merged_file(self) -> bool:
            entered.set()
            assert release.wait(3)
            return True

    battle.ctx.battle_assistant_config = Config()
    for context in (battle.agent_context, battle.dodge_context, battle.target_context):
        monkeypatch.setattr(context, 'init_auto_op', lambda **_: None)
    worker = Thread(target=battle.init_auto_op, args=('Session',))
    worker.start()
    try:
        assert entered.wait(2)
        assert not first.start_running_async()
    finally:
        release.set()
        worker.join(3)
        first.stop_running()
        replacement.stop_running()
    assert not worker.is_alive()
    assert battle.auto_op is replacement
