"""Offline checks through the native loader, rule matcher and operation executor."""

from __future__ import annotations

import shutil
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import yaml

from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.auto_battle_config import (
    get_auto_battle_op_config_list,
)
from zzz_od.application.battle_assistant.combo_editor.model import (
    Rule,
    Step,
    compile_preset,
)
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

if TYPE_CHECKING:
    from one_dragon.base.conditional_operation.state_handler import StateHandler
    from zzz_od.context.zzz_context import ZContext


# Keep unset timestamps (-1) outside the longest opener window (999999 s).
NOW = 1_800_000_000.0
TEAM = ('remielle', 'phoenix', 'velina')
RULES = (Rule('remielle', 'Burst'), Rule('velina', 'Burst'))
ASSIST = Step('quick_assist', condition='quick_assist_prompt')
PRESET = 'Remielle M2 - Phoenix - Velina'


@pytest.fixture
def presets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    directory = tmp_path / 'config' / 'auto_battle'
    directory.mkdir(parents=True)
    return directory


def load(name: str, merged: bool, inputs: list[str]) -> AutoBattleOperator:
    # No ZContext initialization, controller, game client or user settings.
    battle = AutoBattleContext(cast('ZContext', SimpleNamespace()))

    def basic(press: bool, press_time: float | None, release: bool) -> None:
        inputs.append(f'basic {press} {press_time} {release}')

    def special(press: bool, press_time: float | None, release: bool) -> None:
        inputs.append(f'special {press} {press_time} {release}')

    battle.quick_assist = lambda: inputs.append('assist')
    battle.normal_attack = basic
    battle.special_attack = special
    operator = AutoBattleOperator(battle, 'auto_battle', name, read_from_merged=merged)
    assert operator.get_template_name() == name
    operator.init()
    return operator


@pytest.mark.parametrize(
    ('front', 'age', 'merged', 'expected'),
    [
        ('蕾米埃尔', 0.1, True, ['assist']),
        ('蕾米埃尔', None, False, []),
        ('维琳娜', 1.0, False, ['assist']),
        ('维琳娜', 1.01, True, []),
    ],
)
def test_skip_only_assist(
    presets: Path, front: str, age: float | None, merged: bool, expected: list[str]
) -> None:
    steps = [ASSIST, Step('basic', 2), Step('wait', 0.01), Step('special', 1)]
    original = compile_preset(TEAM, {'Burst': steps}, RULES)
    steps[1] = Step('basic', 1.5)
    edited = compile_preset(TEAM, {'Burst': steps}, RULES)
    assert original != edited
    (presets / 'Edited.yml').write_text(yaml.safe_dump(edited), encoding='utf-8')
    assert [item.value for item in get_auto_battle_op_config_list('auto_battle')] == [
        'Edited'
    ]

    inputs: list[str] = []
    op = load('Edited', merged, inputs)
    try:
        assert op.team_list == [['蕾米埃尔', '菲欧妮', '维琳娜']]
        assert not op.fallback_attack_enabled
        assert op.auto_lock_interval == op.auto_turn_interval == 0
        assert op.normal_scene.match_execution(NOW) is None
        service = op.state_record_service
        service.update_state(StateRecord(f'前台-{front}', NOW))
        if age is not None:
            service.update_state(StateRecord('按键可用-快速支援', NOW - age))
        match = op.normal_scene.match_execution(NOW)
        assert match is not None
        assert match.op_list[-2].op_name == '等待秒数 0.01'
        assert OperationExecutor(match.op_list, NOW).run_async().result(timeout=5)
        assert inputs == [*expected, 'basic True 1.5 False', 'special True 1 False']
    finally:
        op.dispose()


def count_leaves(handlers: list[StateHandler]) -> int:
    return sum(
        count_leaves(h.sub_handlers) if h.sub_handlers else int(bool(h.op_list))
        for h in handlers
    )


def test_original_remielle_variants_in_isolation(presets: Path) -> None:
    source = Path(__file__).resolve().parents[1] / 'config' / 'auto_battle'
    variants = []
    for suffix in ('sample', 'merged'):
        filename = f'{PRESET}.{suffix}.yml'
        shutil.copyfile(source / filename, presets / filename)
        variants.append(
            yaml.safe_load((presets / filename).read_text(encoding='utf-8'))
        )
    assert variants[0] == variants[1]
    for merged in (False, True):
        op = load(PRESET, merged, [])
        try:
            assert [count_leaves(scene.handlers) for scene in op.scenes] == [10, 1, 23]
            assert [scene.original_data for scene in op.scenes] == variants[0]['scenes']
            op.state_record_service.update_state(StateRecord('前台-蕾米埃尔', NOW))
            match = op.normal_scene.match_execution(NOW)
            assert match is not None
            actions = [item.op_name for item in match.op_list]
            assert actions[:14] == (
                ['按键-普通攻击按下', '等待秒数 0.50'] * 4
                + ['按键-普通攻击松开']
                + ['按键-特殊攻击按下', '等待秒数 0.50'] * 2
                + ['按键-特殊攻击松开']
            )
        finally:
            op.dispose()


@pytest.mark.parametrize(
    ('steps', 'message'),
    [
        ([Step('unknown')], 'step 1: choose'),
        ([Step('basic'), ASSIST], 'step 2: move'),
        ([Step('wait')], 'step 1: enter'),
        ([Step('wait', float('nan'))], 'step 1: enter'),
        ([Step('basic', -1)], 'step 1: enter'),
        ([Step('quick_assist')], 'step 1: use'),
        ([Step('special', condition='invisible')], 'step 1: select'),
        ([Step('basic', on_false='wait')], 'step 1: choose'),
        ([ASSIST], 'step 1: add'),
    ],
)
def test_unsupported_step_blocks_compilation(steps: list[Step], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        compile_preset(TEAM, {'Burst': steps}, RULES)


def test_reject_invalid_references() -> None:
    combos = {'Burst': [Step('basic')]}
    for invalid in ('sunbringer', 'remielle'):
        with pytest.raises(ValueError, match='Team slot 2'):
            compile_preset(['remielle', invalid], combos, RULES)
    with pytest.raises(ValueError, match='Rule 2'):
        compile_preset(['remielle'], combos, RULES)
    with pytest.raises(ValueError, match='Rule 1'):
        compile_preset(TEAM, combos, [Rule('remielle', 'Missing')])


def test_audited_remielle_decisions(
    presets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay the eight observation groups without dispatching game inputs."""
    source = Path(__file__).resolve().parents[1] / 'config' / 'auto_battle'
    shutil.copyfile(source / f'{PRESET}.merged.yml', presets / f'{PRESET}.merged.yml')
    op = load(PRESET, True, [])
    done = '自定义-开场连招完成'
    stage = '自定义-开场-维琳娜'
    ex = '自定义-开场-维琳娜EX完成'
    timer = '自定义-失衡时间'
    prompt = '按键可用-快速支援'
    chain = '按键可用-连携技'
    stacks = '蕾米埃尔-虚曜'
    phoenix = '前台-菲欧妮'
    remielle = '前台-蕾米埃尔'
    velina = '前台-维琳娜'
    ultimate = '按键可用-终结技'

    def observe(
        signals: dict[str, int],
        expected: str,
        *,
        event: str = '',
        aged: str = '',
        age: float = 0,
    ) -> list[str]:
        for name in op.usage_states:
            op.state_record_service.get_state_recorder(name).reset_to_initial()
        for name, value in signals.items():
            record = StateRecord(name, NOW - age if name == aged else NOW, value)
            op.state_record_service.get_state_recorder(name).update_state_record(record)
        scene = op.trigger_2_scene[event] if event else op.normal_scene
        match = scene.match_execution(NOW)
        if not expected:
            assert match is None
            return []
        assert match is not None and expected in match.expr_display
        return [item.op_name for item in match.op_list]

    try:
        opener = observe({remielle: 1}, 'Opener Step 1')
        assert opener.count('按键-切换角色-下一个') == 2
        assert opener[-1] == f'设置状态 {stage}'
        second = observe({velina: 1, stage: 1}, 'Opener Step 2:')
        assert second.index(f'设置状态 {ex}') < second.index('按键-快速支援')
        assert f'设置状态 {done}' not in second

        retry = {velina: 1, ex: 1}
        observe(retry, 'Opener Step 2c')
        retry[prompt] = 1
        observe(retry, 'Opener Step 2c', aged=prompt, age=1.01)
        observe(retry, 'Opener Step 2b', aged=prompt, age=0.1)
        observe(retry, 'Quick Assist trigger', event=prompt)

        assert f'设置状态 {done}' in observe({phoenix: 1}, 'Opener Step 3')
        observe({phoenix: 1, done: 1}, 'Phoenix Basic Attack')
        observe({remielle: 1, done: 1}, 'Remielle Fallback Basic')

        # Intercept after priority selection and before the trigger starts inputs.
        selected: Queue[str] = Queue()
        monkeypatch.setattr(op, '_trigger_scene', selected.put)
        op.is_running = True
        op.batch_update_states([StateRecord(prompt, NOW), StateRecord(chain, NOW)])
        assert selected.get(timeout=2) == chain
        op.is_running = False
        offers = {
            chain: 1,
            prompt: 1,
            stacks: 3,
            '连携技-1-菲欧妮': 1,
            '连携技-2-维琳娜': 1,
        }
        choice = observe(offers, 'Velina/Phoenix priority', event=chain)
        assert choice == ['按键-连携技-右', '等待秒数 0.50']
        lone = {chain: 1, stacks: 3, '连携技-1-蕾米埃尔': 1}
        observe(lone, '', event=chain)
        assert (
            observe(lone, 'Standard chain', event=chain, aged=stacks, age=1.01)[0]
            == '按键-连携技-左'
        )

        pyre = {phoenix: 1, done: 1, '菲欧妮-燔焰': 90}
        stun = {**pyre, timer: 1}
        observe(stun, 'Phoenix Stun Purifying Flame', aged=timer, age=2.5)
        observe(stun, 'Phoenix Basic Attack', aged=timer, age=2.51)
        observe({**stun, ultimate: 1}, 'Phoenix Stun Ultimate', aged=timer, age=2.5)

        resources = {**pyre, stacks: 3, '前台-能量': 40}
        reserve = {**resources, '后台-蕾米埃尔': 1}
        burn = {**reserve, '目标-异常-灼烧': 1}
        observe(burn, 'Phoenix Purifying Flame')
        observe(reserve, 'Phoenix Transition to Remielle')
        observe(resources, 'Phoenix EX Special Chain')
        for signals in (burn, reserve, resources):
            observe({**signals, ultimate: 1}, 'Phoenix Ultimate')

        wind = {velina: 1, done: 1, timer: 1, '维琳娜-风华': 85, '前台-能量': 40}
        observe(wind, 'Velina High Windbite', aged=timer, age=1)
        wind['维琳娜-风华'] = 84
        observe(wind, 'Velina Tap EX', aged=timer, age=1)
        wind['前台-能量'] = 39
        observe(wind, 'Velina Fallback Basic', aged=timer, age=1)

        burst = {remielle: 1, done: 1, timer: 1, stacks: 2, '蕾米埃尔-浮晖': 89}
        observe(burst, 'Remielle Stun Burst', aged=timer, age=10)
        observe(burst, 'Remielle Fallback Basic', aged=timer, age=10.01)
        burst['蕾米埃尔-浮晖'] = 90
        observe(burst, 'Remielle Discharge', aged=timer, age=10.01)
        observe({done: 1}, '')
    finally:
        op.dispose()
