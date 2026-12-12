"""Exercise native rule loading, event selection and cancellation without a controller."""

from __future__ import annotations

import shutil
import time
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import yaml

from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.capabilities import (
    CONDITIONS,
    ComboStep,
    detectable_states,
)
from zzz_od.application.battle_assistant.combo_editor.model import (
    Rule,
    Step,
    compile_preset,
)
from zzz_od.application.battle_assistant.combo_editor.rules import (
    compile_rules,
    expand_preset,
    validate_preset,
)
from zzz_od.auto_battle.auto_battle_agent_context import TeamInfo
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

if TYPE_CHECKING:
    from collections.abc import Iterator

    from zzz_od.context.zzz_context import ZContext


TEAM = ('remielle', 'phoenix', 'velina')
RULES = (Rule('remielle', 'Shared'), Rule('velina', 'Shared'))
PROMPT = CONDITIONS['quick_assist_prompt']
CHAIN = '按键可用-连携技'
ASSIST = Step('quick_assist', condition='quick_assist_prompt')
ROOT = Path(__file__).resolve().parents[1] / 'config'
PRESET = 'Remielle M2 - Phoenix - Velina'


def compile_steps(*steps: Step) -> dict[str, Any]:
    return compile_rules(TEAM, {'Shared': steps}, RULES)


@pytest.fixture
def battle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[AutoBattleContext]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    context = SimpleNamespace()
    result = AutoBattleContext(cast('ZContext', context))
    context.auto_battle_context = result
    yield result
    if result.auto_op is not None:
        result.auto_op.dispose()


def load(battle: AutoBattleContext, data: dict[str, Any]) -> AutoBattleOperator:
    validate_preset(data)
    directory = Path(os_utils.get_work_dir()) / 'config' / 'auto_battle'
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'Draft.yml').write_text(
        yaml.safe_dump(data, sort_keys=False), encoding='utf-8'
    )
    op = AutoBattleOperator(battle, 'auto_battle', 'Draft')
    assert op.get_template_name() == 'Draft'
    op.init()
    battle.auto_op = op
    return op


@pytest.mark.parametrize('size', [1, 2, 3])
def test_reserve_choices_match_native_team_records(
    battle: AutoBattleContext, size: int
) -> None:
    team = TEAM[:size]
    data = compile_rules(team, {'Tap': [Step('basic')]}, [Rule('remielle', 'Tap')])
    names = data['team_list'][0]
    emitted = set()
    for start in range(size):
        battle.agent_context.team_info = TeamInfo(names[start:] + names[:start])
        emitted.update(
            record.state_name
            for record in battle.agent_context._get_agent_state_records(time.time())
        )
    scene = data['scenes'][0]
    handler = scene['handlers'][0]
    for prefix in ('后台', '后台-1', '后台-2'):
        signal = f'{prefix}-{names[-1]}'
        assert (signal in detectable_states(team)) == (signal in emitted)
        handler['states'] = f'[{signal}]'
        scene['triggers'] = [signal]
        if signal in emitted:
            validate_preset(data)
        else:
            with pytest.raises(ValueError, match='states'):
                validate_preset(data)
            handler['states'] = ''
            with pytest.raises(ValueError, match='triggers'):
                validate_preset(data)


@pytest.mark.parametrize('offset', [1, -1])
def test_adjustment_needs_a_timestamp_writer(
    battle: AutoBattleContext, offset: int
) -> None:
    flag = '自定义-Timer'
    data = compile_steps(Step('basic'))
    first, second = data['scenes'][0]['handlers']
    adjustment = {'op_name': '设置状态', 'state': flag, 'seconds_add': offset}
    first['operations'] = [adjustment]
    second['states'] = f'[{flag}, 0, 60]'
    with pytest.raises(ValueError, match='Timer'):
        validate_preset(data)
    first['operations'].extend(
        [
            {'op_name': '设置状态', 'state_list': [flag], 'seconds_add': 0},
            adjustment,
        ]
    )
    op = load(battle, data)
    recorder = op.state_record_service.get_state_recorder(flag)
    adjust, initialize, readjust = op.normal_scene.handlers[0].op_list
    adjust.execute()
    assert recorder.last_record_time == -1
    initialize.execute()
    timestamp = recorder.last_record_time
    assert timestamp > 0
    readjust.execute()
    assert recorder.last_record_time == timestamp - offset


def test_check_root_fields_before_template_expansion() -> None:
    data = compile_steps(Step('basic'))
    data['t-shared'] = data['scenes'][0]['handlers'][0]['operations']
    data['combo_editor'] = {'version': 1}
    validate_preset(data)
    data['scenes'] = []
    for field in ('unrecognized', 123):
        with pytest.raises(ValueError, match='Unsupported preset field'):
            validate_preset({**data, field: True})
    for version in (True, 2):
        with pytest.raises(ValueError, match='Unsupported combo editor version'):
            validate_preset({**data, 'combo_editor': {'version': version}})


def test_existing_model_compatibility_and_shared_edits() -> None:
    steps = [ASSIST, Step('basic', 2), Step('special', 1)]
    original = compile_steps(*steps)
    assert original == compile_preset(TEAM, {'Shared': steps}, RULES)
    steps[1] = ComboStep('basic', 1.5, repeat=2)
    edited = compile_steps(*steps)
    for handler in edited['scenes'][0]['handlers']:
        for child in handler['sub_handlers']:
            basic = child['operations'][-2]
            assert (basic['press'], basic['repeat']) == (1.5, 2)
    assert original != edited


def test_switch_attempts_preserve_order_without_confirming_front(
    battle: AutoBattleContext,
) -> None:
    calls = []
    battle.switch_by_name = calls.append
    battle.switch_next = lambda **_: calls.append('next')
    battle.switch_prev = lambda **_: calls.append('prev')
    op = load(
        battle,
        compile_steps(Step('switch:phoenix'), Step('switch_next'), Step('switch_prev')),
    )
    now = time.time()
    battle.state_record_service.update_state(StateRecord('前台-蕾米埃尔', now))
    match = op.normal_scene.match_execution(now)
    assert OperationExecutor(match.op_list, now).run_async().result(timeout=3)
    assert calls == ['菲欧妮', 'next', 'prev']
    assert (
        battle.state_record_service.get_state_recorder('前台-菲欧妮').last_record_time
        == -1
    )


@pytest.mark.parametrize(
    ('age', 'expected'), [(0.1, ['assist']), (None, []), (1.01, [])]
)
def test_guard_rechecks_after_preceding_event_at_native_rematch(
    battle: AutoBattleContext,
    age: float | None,
    expected: list[str],
) -> None:
    """An event ends before rematch. A single leaf cannot recheck its own later steps."""
    calls = []
    now = time.time()

    def previous(**_: object) -> None:
        calls.append('previous')
        battle.state_record_service.update_state(
            StateRecord(PROMPT, now - (age or 0), is_clear=age is None)
        )

    battle.normal_attack = previous
    battle.quick_assist = lambda: calls.append('assist')
    battle.special_attack = lambda **_: calls.append('following')
    data = compile_steps(ASSIST, Step('special'))
    data['scenes'].append(
        {
            'triggers': [CHAIN],
            'priority': 98,
            'handlers': [{'operations': [{'op_name': '按键-普通攻击'}]}],
        }
    )
    op = load(battle, data)
    battle.state_record_service.update_state(StateRecord('前台-蕾米埃尔', now))
    if not expected:
        battle.state_record_service.update_state(StateRecord(PROMPT, now))
    for scene in (op.trigger_2_scene[CHAIN], op.normal_scene):
        match = scene.match_execution(now)
        assert OperationExecutor(match.op_list, now).run_async().result(timeout=3)
    assert calls == ['previous', *expected, 'following']


def test_preemption_releases_hold_drops_suffix_and_keeps_prior_flag(
    battle: AutoBattleContext,
) -> None:
    held, released, preempted = Event(), Event(), Event()
    calls = []
    flag = '自定义-Interrupted'

    def attack(
        press: bool = False, press_time: float | None = None, release: bool = False
    ) -> None:
        if release:
            calls.append('release')
            released.set()
        elif press and press_time:
            calls.append('hold')
            held.set()
            released.wait(timeout=3)

    battle.normal_attack = attack
    battle.special_attack = lambda **_: calls.append('suffix')
    battle.quick_assist = preempted.set
    data = compile_steps(Step('basic', 2), Step('special'))
    scene = data['scenes'][0]
    scene['priority'] = 10
    scene['handlers'][0]['operations'].insert(0, {'op_name': '设置状态', 'state': flag})
    scene['handlers'].insert(
        0,
        {
            'states': f'[{flag}, 0, 999999]',
            'operations': [{'op_name': '等待秒数', 'seconds': 0.1}],
        },
    )
    data['scenes'].append(
        {
            'triggers': [PROMPT],
            'priority': 95,
            'handlers': [
                {'states': f'[{PROMPT}]', 'operations': [{'op_name': '按键-快速支援'}]}
            ],
        }
    )
    op = load(battle, data)
    service = battle.state_record_service
    service.update_state(StateRecord('前台-蕾米埃尔', time.time()))
    assert op.start_running_async()
    try:
        assert held.wait(timeout=2)
        service.update_state(StateRecord(PROMPT, time.time()))
        assert preempted.wait(timeout=2)
        assert released.is_set()
    finally:
        op.stop_running()
    assert calls == ['hold', 'release']
    assert flag in op.normal_scene.match_execution(time.time()).expr_display
    battle.clear_all_states()
    assert op.normal_scene.match_execution(time.time()) is None
    service.update_state(StateRecord('前台-蕾米埃尔', time.time()))
    assert (
        op.normal_scene.match_execution(time.time()).op_list[0].op_name
        == f'设置状态 {flag}'
    )


@pytest.mark.parametrize('variant', ['sample', 'merged'])
def test_preserve_native_groups_and_edit_one_hold(
    battle: AutoBattleContext, variant: str
) -> None:
    path = ROOT / 'auto_battle' / f'{PRESET}.{variant}.yml'
    original = yaml.safe_load(path.read_text(encoding='utf-8'))
    before = yaml.safe_dump(original, sort_keys=False)
    validate_preset(original)
    assert yaml.safe_dump(original, sort_keys=False) == before
    edited = deepcopy(original)
    opener = edited['scenes'][2]['handlers'][0]['sub_handlers'][0]['operations']
    opener[:9] = [{'op_name': '按键-普通攻击', 'way': '按下', 'press': 1.75}]
    op = load(battle, edited)
    assert [scene.original_data for scene in op.scenes] == edited['scenes']
    now = time.time()
    battle.state_record_service.update_state(StateRecord('前台-蕾米埃尔', now))
    match = op.normal_scene.match_execution(now)
    assert match.op_list[0].press_time == 1.75
    assert match.op_list[1].op_name == '按键-特殊攻击按下'


def test_template_validation_matches_native_expansion(
    battle: AutoBattleContext, tmp_path: Path
) -> None:
    config = tmp_path / 'config'
    states, operations = (
        config / 'auto_battle_state_handler',
        config / 'auto_battle_operation',
    )
    states.mkdir(parents=True)
    operations.mkdir()
    name = '蕾米埃尔-终结技.sample.yml'
    shutil.copyfile(ROOT / 'auto_battle_operation' / name, operations / name)
    state = states / 'Entry.yml'
    state.write_text(
        'handlers: [{states: "[前台-蕾米埃尔]", operations: [{operation_template: 蕾米埃尔-终结技}]}]',
        encoding='utf-8',
    )
    data = compile_steps(Step('basic'))
    data['scenes'][0]['handlers'] = [{'state_template': 'Entry'}]
    op = load(battle, data)
    assert expand_preset(data)['scenes'] == [scene.original_data for scene in op.scenes]
    assert data['scenes'][0]['handlers'] == [{'state_template': 'Entry'}]
    state.write_text('handlers: [{state_template: Entry}]', encoding='utf-8')
    with pytest.raises(ValueError, match='recursive template'):
        validate_preset(data)
    state.unlink()
    with pytest.raises(ValueError, match='state_template'):
        validate_preset(data)


@pytest.mark.parametrize(
    ('step', 'error'),
    [
        (Step('switch:sunna'), 'agent_name'),
        (Step('switch:sunbringer'), 'agent_name'),
        (Step('basic', condition='imaginary'), 'condition'),
        (Step('quick_assist', condition='ultimate_ready'), 'condition'),
        (ComboStep('special', repeat=0), 'repeat'),
        (Step('basic', condition='special_ready', on_false='wait'), 'on_false'),
    ],
)
def test_unavailable_step_is_not_runnable(step: Step, error: str) -> None:
    with pytest.raises(ValueError, match=f'step 1.{error}'):
        compile_steps(step, Step('basic'))


def test_later_guard_cannot_be_hoisted() -> None:
    with pytest.raises(ValueError, match='step 2.condition'):
        compile_steps(Step('basic'), ASSIST, Step('special'))


@pytest.mark.parametrize(
    'condition',
    [
        '[前台-安比]',
        '[自定义-Nonexistent]',
        '[按键禁用-特殊攻击]',
        '[目标-异常-灼烧]',
        '[前台-能量]{50, 10}',
        '[前台-能量, 1]',
        '[前台-能量, 0, nan]',
        '[前台-能量] &',
    ],
)
def test_invalid_native_predicates_report_the_handler(condition: str) -> None:
    data = compile_steps(Step('special'))
    data['scenes'][0]['handlers'][1]['states'] = condition
    with pytest.raises(ValueError, match=r'scenes\[1\].handlers\[2\].states'):
        validate_preset(data)


@pytest.mark.parametrize(
    'operation',
    [
        {'op_name': '按键-切换角色', 'agent_name': '安比'},
        {'op_name': '按键-普通攻击-按下'},
        {'op_name': '按键-特殊攻击-松开'},
        {'op_name': '等待秒数', 'seconds': float('inf')},
        {'op_name': '按键-普通攻击', 'way': '按下'},
        {'op_name': 'conditional_step', 'data': []},
        {'operation_template': '../outside'},
    ],
)
def test_invalid_native_action_reports_its_location(operation: dict[str, Any]) -> None:
    data = compile_steps(Step('special'))
    data['scenes'][0]['handlers'][0]['operations'].append(operation)
    with pytest.raises(ValueError, match=r'handlers\[1\].operations'):
        validate_preset(data)


@pytest.mark.parametrize('guard', ['special_ready', 'ultimate_ready'])
def test_readiness_expires_after_one_second(
    battle: AutoBattleContext, guard: str
) -> None:
    data = compile_steps(Step('special', condition=guard), Step('basic'))
    op = load(battle, data)
    now = time.time()
    battle.state_record_service.update_state(StateRecord('前台-蕾米埃尔', now))
    signal = CONDITIONS[guard]
    for age, count in ((1, 2), (1.01, 1)):
        battle.state_record_service.update_state(StateRecord(signal, now - age))
        assert len(op.normal_scene.match_execution(now).op_list) == count
    battle.state_record_service.update_state(StateRecord(signal, now, is_clear=True))
    assert len(op.normal_scene.match_execution(now).op_list) == 1


def test_unknown_editor_metadata_and_invalid_scene_fields_are_read_only() -> None:
    data = compile_steps(Step('basic'))
    with pytest.raises(ValueError, match='Unsupported combo editor version'):
        validate_preset({**data, 'combo_editor': {'version': 2}})
    with pytest.raises(ValueError, match='auto_lock_interval'):
        validate_preset({**data, 'auto_lock_interval': 'invalid'})
    data['scenes'][0]['triggers'] = ['missing']
    with pytest.raises(ValueError, match=r'scenes\[1\].triggers\[1\]'):
        validate_preset(data)
    data['scenes'][0]['triggers'] = [CHAIN, CHAIN]
    with pytest.raises(ValueError, match=r'scenes\[1\].triggers\[2\]'):
        validate_preset(data)


def test_reject_operation_cycle_with_nested_template_location(
    battle: AutoBattleContext,
    tmp_path: Path,
) -> None:
    directory = tmp_path / 'config' / 'auto_battle_operation'
    directory.mkdir(parents=True)
    for source, target in [('A', 'B'), ('B', 'A')]:
        (directory / f'{source}.yml').write_text(
            yaml.safe_dump({'operations': [{'operation_template': target}]}),
            encoding='utf-8',
        )
    data = compile_steps(Step('basic'))
    data['scenes'][0]['handlers'][0]['operations'] = [{'operation_template': 'A'}]
    with pytest.raises(
        ValueError, match=r'/A.operations.*?/B.operations.*recursive template'
    ):
        validate_preset(data)
