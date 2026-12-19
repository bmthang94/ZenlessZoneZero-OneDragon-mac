"""Replay the native Remielle rule tree with intercepted inputs and deterministic time."""

from __future__ import annotations

import shutil
from concurrent.futures import Future
from copy import deepcopy
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from one_dragon.base.conditional_operation import operator, state_record_service
from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.storage import (
    load_draft,
    save_new,
)
from zzz_od.auto_battle import auto_battle_custom_context
from zzz_od.auto_battle.atomic_op import btn_common, wait
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from one_dragon.base.conditional_operation.state_handler import StateHandler
    from zzz_od.context.zzz_context import ZContext


SOURCE = Path(__file__).resolve().parents[1] / 'config' / 'auto_battle'
PRESET = 'Remielle M2 - Phoenix - Velina'
REMIELLE = '前台-蕾米埃尔'
PHOENIX = '前台-菲欧妮'
VELINA = '前台-维琳娜'
DONE = '自定义-开场连招完成'
STAGE = '自定义-开场-维琳娜'
EX_DONE = '自定义-开场-维琳娜EX完成'
STUN = '自定义-失衡时间'
ASSIST_EVENT = '按键可用-快速支援'
CHAIN_EVENT = '按键可用-连携技'
STACKS = '蕾米埃尔-虚曜'
RADIANCE = '蕾米埃尔-浮晖'
PYRE = '菲欧妮-燔焰'
ENERGY = '前台-能量'
WINDBITE = '维琳娜-风华'
RESERVE = '后台-蕾米埃尔'
BURN = '目标-异常-灼烧'
ULTIMATE = '按键可用-终结技'
FLAGS = {DONE, STAGE, EX_DONE, STUN}

Action = tuple[str, str | float]


class TickFinished(Exception):
    """Stop the normal loop at its first scheduler sleep."""


class InlineExecutor:
    """Deliver state and event callbacks synchronously, without replacing dispatch."""

    @staticmethod
    def submit(function: Callable[..., None], *args: object) -> Future[None]:
        function(*args)
        future: Future[None] = Future()
        future.set_result(None)
        return future


class Replay:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, basic_wait: float, special_wait: float
    ) -> None:
        # Unset timestamps must be older than the longest opener window.
        self.now: float = 1_800_000_000.0
        self.burst: list[Action] = hold('basic', 4, basic_wait) + hold(
            'special', 2, special_wait
        )
        self.trace: list[Action] = []
        self.finished: Queue[Future[bool]] = Queue()
        self.pause_on: float | None = None
        self.pause_after_write: str | None = None
        self.paused: Queue[Event] = Queue()

        monkeypatch.setattr(
            operator, 'time', SimpleNamespace(time=self.clock, sleep=self.end_tick)
        )
        monkeypatch.setattr(
            auto_battle_custom_context, 'time', SimpleNamespace(time=self.clock)
        )
        monkeypatch.setattr(
            btn_common, 'time', SimpleNamespace(sleep=self.button_delay)
        )
        monkeypatch.setattr(wait, 'threading', SimpleNamespace(Event=self.wait_event))
        monkeypatch.setattr(operator, '_od_conditional_op_executor', InlineExecutor())
        monkeypatch.setattr(
            state_record_service, '_state_record_service_executor', InlineExecutor()
        )

        # Supply only recorded HUD observations. A switch or Assist attempt leaves
        # the front agent untouched until an explicit observation arrives.
        ctx = SimpleNamespace(controller=None)
        self.battle: AutoBattleContext = AutoBattleContext(cast('ZContext', ctx))
        ctx.auto_battle_context = self.battle
        self.battle.normal_attack = self.button('basic')
        self.battle.special_attack = self.button('special')
        self.battle.ultimate = self.button('ultimate')
        self.battle.switch_next = self.button('next')
        self.battle.chain_left = self.button('chain-left')
        self.battle.chain_right = self.button('chain-right')
        self.battle.quick_assist = self.assist
        self.op: AutoBattleOperator

        service = self.battle.state_record_service
        update_recorder = service._update_state_recorder

        def record_change(state: StateRecord) -> None:
            update_recorder(state)
            if state.state_name in FLAGS:
                self.trace.append(
                    ('clear' if state.is_clear else 'set', state.state_name)
                )
            if state.state_name == self.pause_after_write:
                self.pause_after_write = None
                gate = Event()
                self.paused.put(gate)
                assert gate.wait(timeout=5), 'State write was never released'

        monkeypatch.setattr(service, '_update_state_recorder', record_change)

    def clock(self) -> float:
        return self.now

    @staticmethod
    def end_tick(_seconds: float) -> None:
        raise TickFinished

    def button_delay(self, seconds: float) -> None:
        self.trace.append(('delay', seconds))

    def wait_event(self) -> Event:
        parent = self

        class RecordedWait(Event):
            def wait(self, timeout: float | None = None) -> bool:
                assert timeout is not None
                parent.trace.append(('wait', timeout))
                if parent.pause_on == timeout:
                    parent.pause_on = None
                    parent.paused.put(self)
                    assert super().wait(timeout=5), (
                        'Interrupted wait was never released'
                    )
                    return True
                return self.is_set()

        return RecordedWait()

    def button(self, name: str) -> Callable[[bool, float | None, bool], None]:
        def attempt(
            press: bool = False, press_time: float | None = None, release: bool = False
        ) -> None:
            assert press_time is None
            if release:
                self.trace.append((name, 'up'))
            elif press:
                self.trace.append((name, 'down'))
            else:
                self.trace.append((name, 'tap'))

        return attempt

    def assist(self) -> None:
        self.trace.append(('assist', 'attempt'))

    def open(self, name: str, merged: bool) -> AutoBattleOperator:
        op = AutoBattleOperator(
            self.battle, 'auto_battle', name, read_from_merged=merged
        )
        assert op.get_template_name() == name
        op.init()
        self.op = self.battle.auto_op = op
        task_done = op._on_task_done

        def record_result(future: Future[bool]) -> None:
            task_done(future)
            self.finished.put(future)

        op._on_task_done = record_result
        self.battle.last_check_in_battle = True
        op._input_token = op._input_admission.start()
        assert op._input_token is not None
        op.is_running = True
        return op

    def observe(self, state: str, value: int = 1, *, age: float = 0) -> None:
        """Write an observation without separately notifying the event dispatcher."""
        self.battle.state_record_service._update_state_recorder(
            StateRecord(state, self.now - age, value)
        )

    def remove(self, state: str) -> None:
        self.battle.state_record_service._update_state_recorder(
            StateRecord(state, is_clear=True)
        )

    def timestamp(self, name: str) -> float:
        recorder = self.battle.state_record_service.get_state_recorder(name)
        assert recorder is not None
        return recorder.last_record_time

    def event(self, *states: str) -> None:
        self.battle.state_record_service.batch_update_states(
            [StateRecord(state, self.now) for state in states]
        )

    def start_normal(self) -> None:
        self.trace.clear()
        with pytest.raises(TickFinished):
            self.op._normal_scene_loop()

    def result(self) -> bool:
        return self.finished.get(timeout=5).result()

    def check(self, expected: list[Action]) -> None:
        assert self.result() is True
        assert self.trace == expected
        self.now += 0.125

    def normal(self, expected: list[Action]) -> None:
        self.start_normal()
        self.check(expected)


def hold(button: str, repeats: int, seconds: float = 0.5) -> list[Action]:
    return [(button, 'down'), ('wait', seconds)] * repeats + [(button, 'up')]


def basic_taps(repeats: int) -> list[Action]:
    return [('basic', 'tap'), ('delay', 0.1)] * repeats


DOUBLE_NEXT: list[Action] = [('next', 'tap'), ('wait', 0.2)] * 2
ASSIST: list[Action] = [('assist', 'attempt'), ('wait', 0.5)]
ULT: list[Action] = [('ultimate', 'tap'), ('wait', 1.5)]
NEXT: list[Action] = [('next', 'tap'), ('wait', 0.2)]


def leaf_count(handlers: list[StateHandler]) -> int:
    return sum(
        leaf_count(handler.sub_handlers)
        if handler.sub_handlers
        else int(bool(handler.op_list))
        for handler in handlers
    )


def editable_bursts(handlers: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    for handler in handlers:
        name = handler.get('debug_name', '')
        if name.startswith(
            (
                'Opener Step 1:',
                'Remielle Stun Ultimate',
                'Remielle Stun Burst',
                'Remielle Discharge',
            )
        ):
            yield handler['operations']
        yield from editable_bursts(handler.get('sub_handlers', []))


def edit_burst_waits(
    data: dict[str, Any],
    basic_wait: float,
    special_wait: float,
    *,
    current: tuple[float, float] = (0.5, 0.5),
) -> None:
    bursts = list(editable_bursts(data['scenes'][2]['handlers']))
    assert len(bursts) == 4
    for operations in bursts:
        for button_name, repeat, old_seconds, new_seconds in (
            ('按键-普通攻击-按下', 4, current[0], basic_wait),
            ('按键-特殊攻击-按下', 2, current[1], special_wait),
        ):
            waits = [
                operations[index + 1]
                for index, operation in enumerate(operations)
                if operation['op_name'] == button_name
            ]
            assert waits == [{'op_name': '等待秒数', 'seconds': old_seconds}] * repeat
            for operation in waits:
                operation['seconds'] = new_seconds


@pytest.fixture(scope='module', params=['sample', 'merged'])
def variant(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(
    scope='module', params=['source', 'round-trip', 'basic-edit', 'special-edit']
)
def document(
    request: pytest.FixtureRequest,
    variant: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, float, float]:
    root = tmp_path_factory.mktemp('remielle')
    presets = root / 'config' / 'auto_battle'
    presets.mkdir(parents=True)
    filename = f'{PRESET}.{variant}.yml'
    shutil.copyfile(SOURCE / filename, presets / filename)
    mode = request.param
    basic_wait = 0.375 if mode == 'basic-edit' else 0.5
    special_wait = 0.625 if mode == 'special-edit' else 0.5
    if mode == 'source':
        return root, PRESET, basic_wait, special_wait

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os_utils, 'get_work_dir', lambda: str(root))
        baseline = load_draft(PRESET)
        assert baseline == ConditionalOperatorLoader.load_yaml_config(
            ['auto_battle'], PRESET, read_from_merged=variant == 'merged'
        )
        draft = deepcopy(baseline)
        edit_burst_waits(draft, basic_wait, special_wait)
        name = f'{PRESET} {mode}'
        assert save_new(name, draft) == name
        for merged in (False, True):
            assert (
                ConditionalOperatorLoader.load_yaml_config(
                    ['auto_battle'], name, read_from_merged=merged
                )
                == draft
            )
        restored = deepcopy(draft)
        edit_burst_waits(restored, 0.5, 0.5, current=(basic_wait, special_wait))
        assert restored == baseline
        assert (presets / filename).read_bytes() == (SOURCE / filename).read_bytes()
        assert load_draft(PRESET) == baseline
    return root, name, basic_wait, special_wait


@pytest.fixture
def replay(
    document: tuple[Path, str, float, float],
    variant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Replay]:
    root, name, basic_wait, special_wait = document
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(root))
    runner = Replay(monkeypatch, basic_wait, special_wait)
    op = runner.open(name, merged=variant == 'merged')
    try:
        assert op.team_list == [['蕾米埃尔', '菲欧妮', '维琳娜']]
        assert op.fallback_attack_enabled is False
        assert op.auto_lock_interval == op.auto_turn_interval == 0
        assert (
            op.check_dodge_interval,
            op.check_agent_interval,
            op.check_chain_interval,
            op.check_quick_interval,
            op.abnormal_status_interval,
        ) == (0.02, 0.2, 0.5, 0.5, 1)
        assert [leaf_count(scene.handlers) for scene in op.scenes] == [10, 1, 23]
        assert [scene.priority for scene in op.scenes] == [98, 95, 10]
        assert [scene.interval_seconds for scene in op.scenes] == [0.5, 0.5, 0.05]
        assert [scene.triggers for scene in op.scenes] == [
            [CHAIN_EVENT],
            [ASSIST_EVENT],
            [],
        ]
        assert {name for name in op.usage_states if name.startswith('自定义-')} == FLAGS
        yield runner
    finally:
        op.dispose()


def test_opener_waits_for_supplied_velina(replay: Replay) -> None:
    replay.observe(REMIELLE)
    replay.normal(
        replay.burst + NEXT + [('next', 'tap'), ('wait', 0.3), ('set', STAGE)]
    )
    assert replay.timestamp(STAGE) > 0
    assert replay.timestamp(REMIELLE) > 0
    assert replay.timestamp(VELINA) == replay.timestamp(DONE) == -1
    replay.normal([('wait', 0.1)])

    replay.observe(VELINA)
    replay.normal(
        [('special', 'tap'), ('wait', 0.5)]
        + hold('special', 3)
        + [('set', EX_DONE)]
        + ASSIST
    )
    assert replay.timestamp(EX_DONE) > 0
    assert replay.timestamp(DONE) == replay.timestamp(PHOENIX) == -1

    replay.observe(PHOENIX)
    replay.normal([('clear', STAGE), ('clear', EX_DONE), ('set', DONE)])
    assert replay.timestamp(STAGE) == replay.timestamp(EX_DONE) == 0
    assert replay.timestamp(DONE) > 0


def test_velina_assist_retry_and_event_preemption(replay: Replay) -> None:
    replay.observe(VELINA)
    replay.observe(EX_DONE)
    for _ in range(2):
        replay.normal([('wait', 0.2)])

    for _ in range(2):
        replay.observe(ASSIST_EVENT, age=1.01)
        replay.normal([('wait', 0.2)])
    for age in (1.0, 0.1):
        replay.observe(ASSIST_EVENT, age=age)
        replay.normal(ASSIST)

    replay.remove(ASSIST_EVENT)
    ex_time = replay.timestamp(EX_DONE)
    replay.pause_on = 0.2
    replay.start_normal()
    waiting = replay.paused.get(timeout=5)
    replay.event(ASSIST_EVENT)
    assert waiting.is_set()
    assert sorted([replay.result(), replay.result()]) == [False, True]
    assert replay.trace == [('wait', 0.2)] + ASSIST
    assert replay.op.current_execution_info.trigger == ASSIST_EVENT
    assert replay.timestamp(EX_DONE) == ex_time
    assert replay.timestamp(DONE) == -1
    replay.now += 0.125
    replay.remove(ASSIST_EVENT)
    replay.normal([('wait', 0.2)])


def test_interruption_keeps_velina_write_but_drops_assist(replay: Replay) -> None:
    replay.observe(VELINA)
    replay.observe(STAGE)
    replay.observe('连携技-1-菲欧妮')
    replay.pause_after_write = EX_DONE
    replay.start_normal()
    writing = replay.paused.get(timeout=5)
    try:
        assert replay.timestamp(EX_DONE) == replay.now
        replay.event(CHAIN_EVENT)
    finally:
        writing.set()

    assert sorted([replay.result(), replay.result()]) == [False, True]
    assert replay.trace == (
        [('special', 'tap'), ('wait', 0.5)]
        + hold('special', 3)
        + [('set', EX_DONE)]
        + [('special', 'up')] * 3
        + [('chain-left', 'tap'), ('wait', 0.5)]
    )
    assert replay.timestamp(EX_DONE) == replay.now
    assert replay.timestamp(DONE) == replay.timestamp(STUN) == -1
    replay.now += 0.125
    replay.normal([('wait', 0.2)])


def test_phoenix_alone_completes_opener(replay: Replay) -> None:
    replay.observe(PHOENIX)
    replay.normal([('clear', STAGE), ('clear', EX_DONE), ('set', DONE)])
    done_time = replay.timestamp(DONE)
    assert done_time > 0
    replay.normal(basic_taps(4))
    replay.observe(REMIELLE)
    replay.normal(basic_taps(3) + NEXT)
    assert replay.timestamp(DONE) == done_time


@pytest.mark.parametrize('offer', ['velina-right', 'remielle-fresh', 'remielle-stale'])
def test_chain_batch_priority_and_interrupted_suffix(
    replay: Replay, offer: str
) -> None:
    replay.observe(REMIELLE)
    replay.observe(STACKS, 3, age=1.01 if offer == 'remielle-stale' else 0)
    if offer == 'velina-right':
        replay.observe('连携技-1-菲欧妮')
        replay.observe('连携技-2-维琳娜')
    else:
        replay.observe('连携技-1-蕾米埃尔')

    replay.pause_on = 0.2
    replay.start_normal()
    waiting = replay.paused.get(timeout=5)
    assert replay.trace == replay.burst + NEXT
    original = replay.op.running_executor
    replay.event(ASSIST_EVENT, CHAIN_EVENT)

    if offer == 'remielle-fresh':
        assert replay.op.running_executor is original
        assert not waiting.is_set()
        waiting.set()
        replay.check(
            replay.burst + NEXT + [('next', 'tap'), ('wait', 0.3), ('set', STAGE)]
        )
        assert replay.timestamp(STAGE) > 0
    else:
        side = 'chain-right' if offer == 'velina-right' else 'chain-left'
        assert waiting.is_set()
        assert sorted([replay.result(), replay.result()]) == [False, True]
        # The native executor releases any asynchronous button presses on stop.
        cleanup = [('basic', 'up')] * 4 + [('special', 'up')] * 2
        assert replay.trace == replay.burst + NEXT + cleanup + [
            (side, 'tap'),
            ('wait', 0.5),
        ]
        assert replay.op.current_execution_info.trigger == CHAIN_EVENT
        assert replay.timestamp(STAGE) == -1

        replay.now += 0.125
        replay.observe(VELINA)
        replay.normal([('wait', 0.1)])

        replay.pause_on = 0.1
        replay.start_normal()
        waiting = replay.paused.get(timeout=5)
        current = replay.op.running_executor
        # Chain is still cooling down. The simultaneous Assist must not run.
        replay.event(CHAIN_EVENT, ASSIST_EVENT)
        assert replay.op.running_executor is current
        assert not waiting.is_set()
        waiting.set()
        replay.check([('wait', 0.1)])

    assert replay.timestamp(STUN) == replay.timestamp(DONE) == -1


def test_phoenix_stun_boundary_and_ultimate(replay: Replay) -> None:
    replay.observe(DONE)
    replay.observe(PHOENIX)
    replay.observe(PYRE, 90)
    replay.observe(STUN, age=2.5)
    timer = replay.timestamp(STUN)
    replay.normal(hold('basic', 3) + DOUBLE_NEXT)
    assert replay.timestamp(STUN) == timer
    replay.observe(STUN, age=2.51)
    replay.normal(basic_taps(4))
    replay.observe(STUN, age=2.5)
    replay.observe(ULTIMATE)
    replay.normal(ULT + DOUBLE_NEXT)


@pytest.mark.parametrize('ultimate', [False, True])
def test_phoenix_burn_reserve_and_energy_priority(
    replay: Replay, ultimate: bool
) -> None:
    replay.observe(DONE)
    replay.observe(PHOENIX)
    replay.observe(PYRE, 90)
    replay.observe(STACKS, 3)
    replay.observe(ENERGY, 40)
    replay.observe(RESERVE)
    replay.observe(BURN)
    if ultimate:
        replay.observe('菲欧妮-终结技可用')
    replay.normal(ULT if ultimate else hold('basic', 3) + [('set', STUN)] + NEXT)
    if ultimate:
        assert replay.timestamp(STUN) == -1
    else:
        assert replay.timestamp(STUN) > 0
        # Age out the window for the independent main-loop priority check.
        replay.observe(STUN, age=10.01)
    replay.remove(BURN)
    replay.normal(ULT if ultimate else DOUBLE_NEXT)
    replay.remove(RESERVE)
    replay.normal(ULT if ultimate else [('special', 'tap'), ('wait', 0.5)] * 3)


def test_velina_windbite_energy_and_prompt_priority(replay: Replay) -> None:
    replay.observe(DONE)
    replay.observe(VELINA)
    replay.observe(STUN, age=1)
    replay.observe(WINDBITE, 85)
    replay.observe(ENERGY, 40)
    replay.normal(hold('basic', 5) + ASSIST)
    replay.observe(WINDBITE, 84)
    replay.normal([('special', 'tap'), ('wait', 0.3)] + ASSIST)
    replay.observe(ENERGY, 39)
    replay.normal(basic_taps(3))


def test_remielle_stun_radiance_and_unknown_front(replay: Replay) -> None:
    replay.observe(DONE)
    done_time = replay.timestamp(DONE)
    replay.observe(REMIELLE)
    replay.observe(STACKS, 2)
    replay.observe(RADIANCE, 89)
    replay.observe(STUN, age=10)
    replay.normal(replay.burst + NEXT)
    replay.observe(STUN, age=10)
    replay.observe('蕾米埃尔-终结技可用')
    replay.normal(ULT + replay.burst + NEXT)
    replay.remove('蕾米埃尔-终结技可用')
    replay.observe(STUN, age=10.01)
    replay.normal(basic_taps(3) + NEXT)
    replay.observe(RADIANCE, 90)
    replay.normal(replay.burst + NEXT)
    assert replay.timestamp(DONE) == done_time

    replay.observe('前台-安比')
    previous = replay.op.running_executor
    replay.start_normal()
    assert replay.op.running_executor is previous
    assert replay.op.running_executor_cnt.get() == 0
    assert replay.trace == []
