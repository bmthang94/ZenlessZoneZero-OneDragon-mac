"""Trace PlayCover routes through native actions without sending device input."""

from __future__ import annotations

import json
import shutil
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import yaml

from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.controller.pc_controller_base import PcControllerBase
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.model import (
    Rule,
    Step,
    compile_preset,
)
from zzz_od.application.battle_assistant.combo_editor.rules import validate_preset
from zzz_od.application.battle_assistant.combo_editor.storage import load_draft
from zzz_od.application.battle_assistant.combo_editor.team_generator import (
    compile_team_description,
    load_team_description,
)
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle.auto_battle_agent_context import TeamInfo
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.config.game_config import GameConfig
from zzz_od.controller.zzz_pc_controller import ZPcController

if TYPE_CHECKING:
    from one_dragon.base.geometry.point import Point
    from zzz_od.context.zzz_context import ZContext

TEAM = ['蕾米埃尔', '菲欧妮', '维琳娜']
PRESET = 'Remielle M2 - Phoenix - Velina'
NEXT = '按键-切换角色-下一个'
PREVIOUS = '按键-切换角色-上一个'
ASSIST = '按键-快速支援'
SWITCH = '按键-切换角色'
PROMPT = '按键可用-快速支援'
BASIC = '按键-普通攻击'
SPECIAL = '按键-特殊攻击'


def draft(*operations: dict[str, Any]) -> dict[str, Any]:
    data = compile_preset(
        ['remielle', 'phoenix', 'velina'],
        {'Burst': [Step('basic')]},
        [Rule('remielle', 'Burst')],
    )
    data['scenes'][0]['handlers'][0]['operations'] = list(operations)
    return data


def guarded(action: dict[str, Any]) -> dict[str, Any]:
    return {
        'op_name': 'conditional_step',
        'data': [PROMPT, 'skip', '0', json.dumps({**action, 'post_delay': 0.1})],
    }


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))


class Trace:
    """Intercept the device boundary below the controller's routing decisions."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[str] = []
        self.controller: ZPcController = ZPcController(GameConfig(1), 'offline')
        self.controller.touch_ui_enabled = True
        context = SimpleNamespace(
            controller=self.controller, debug_trace_bus=SimpleNamespace(enabled=False)
        )
        self.battle: AutoBattleContext = AutoBattleContext(cast('ZContext', context))
        context.auto_battle_context = self.battle
        self.battle.agent_context.team_info = TeamInfo(TEAM)

        def point_name(pos: Point) -> str:
            coords = {
                **self.controller.TOUCH_BUTTON_POS,
                'basic': self.controller.TOUCH_NORMAL_ATTACK,
            }
            return next(
                name for name, point in coords.items() if point.tuple() == pos.tuple()
            )

        def click(
            controller: PcControllerBase, pos: Point, press_time: float, pc_alt: bool
        ) -> bool:
            self.events.append(f'click {point_name(pos)}')
            return True

        def down(controller: PcControllerBase, pos: Point) -> bool:
            self.events.append(f'down {point_name(pos)}')
            controller._touch_held = True
            return True

        def up(controller: PcControllerBase) -> None:
            if controller._touch_held:
                self.events.append('up')
                controller._touch_held = False

        monkeypatch.setattr(PcControllerBase, 'click', click)
        monkeypatch.setattr(PcControllerBase, 'touch_down', down)
        monkeypatch.setattr(PcControllerBase, 'touch_up', up)
        monkeypatch.setattr(
            PcControllerBase, 'btn_tap', lambda _, key: self.events.append(f'key {key}')
        )
        monkeypatch.setattr(
            PcControllerBase,
            'btn_press',
            lambda _, key, press_time: self.events.append(f'press {key}'),
        )
        monkeypatch.setattr(
            PcControllerBase,
            'btn_release',
            lambda _, key: self.events.append(f'release {key}'),
        )

    def run(self, *actions: dict[str, Any]) -> None:
        for action in actions:
            self.battle.atomic_op_factory.get_atomic_op(
                OperationDef(action), team_names=TEAM
            ).execute()

    def observe(self, state: str) -> None:
        self.battle.state_record_service.update_state(StateRecord(state, time.time()))


@pytest.fixture
def trace(monkeypatch: pytest.MonkeyPatch) -> Trace:
    return Trace(monkeypatch)


@pytest.mark.parametrize(
    'name, key',
    [
        (PREVIOUS, 'c'),
        ('按键-连携技-左', 'q'),
        ('按键-连携技-右', 'e'),
        ('按键-连携技-取消', 'mouse_middle'),
    ],
)
def test_desktop_binding_is_not_a_touch_route(
    trace: Trace, name: str, key: str
) -> None:
    action = {'op_name': name}
    data = draft(action)
    validate_preset(data)
    trace.run(action)
    assert trace.events == [f'key {key}']
    with pytest.raises(
        ValueError, match=r'scenes\[1\].handlers\[1\].operations\[1\].*PlayCover'
    ):
        validate_touch_preset(data)
    trace.controller.touch_ui_enabled = False
    trace.events.clear()
    trace.run(action)
    assert any(event == f'key {key}' for event in trace.events)


@pytest.mark.parametrize(
    'name, route',
    [
        (NEXT, 'switch_next'),
        (BASIC, 'basic'),
        (SPECIAL, 'special_attack'),
        ('按键-闪避', 'dodge'),
        ('按键-终结技', 'ultimate'),
    ],
)
def test_supported_direct_buttons(trace: Trace, name: str, route: str) -> None:
    action = {'op_name': name}
    validate_touch_preset(draft(action))
    trace.run(action)
    assert trace.events == [f'click {route}']


@pytest.mark.parametrize('targeted', [SWITCH, ASSIST])
@pytest.mark.parametrize(
    'position, expected', [(1, []), (2, ['click switch_next']), (3, ['key c'])]
)
def test_dynamic_target_depends_on_detected_order(
    trace: Trace, targeted: str, position: int, expected: list[str]
) -> None:
    order = TEAM[:2]
    order.insert(position - 1, TEAM[2])
    trace.battle.agent_context.team_info = TeamInfo(order)
    action = {'op_name': targeted}
    if targeted == SWITCH:
        action['agent_name'] = TEAM[2]
    else:
        trace.observe(f'快速支援-{TEAM[2]}')
        trace.observe(PROMPT)
    data = draft(action)
    validate_preset(data)
    with pytest.raises(ValueError, match='slot 3'):
        validate_touch_preset(data)
    trace.run(action)
    assert trace.events == expected
    if position == 3:
        # Team prediction advanced despite the lack of any touch click.
        record = trace.battle.state_record_service.get_state_recorder(f'前台-{TEAM[2]}')
        assert record.last_record_time > 0


def test_unknown_assist_target_sends_nothing_even_with_a_prompt(trace: Trace) -> None:
    trace.observe(PROMPT)
    action = guarded({'op_name': ASSIST})
    trace.run(action)
    assert trace.events == []
    with pytest.raises(ValueError, match=r'data\[4\].*Quick Assist'):
        validate_touch_preset(draft(action))


@pytest.mark.parametrize('name', [PREVIOUS, SWITCH, NEXT])
def test_guarded_switch_routes(trace: Trace, name: str) -> None:
    trace.observe(PROMPT)
    inner = {'op_name': name}
    if name == SWITCH:
        inner['agent_name'] = TEAM[2]
    action = guarded(inner)
    data = draft(action)
    trace.run(action)
    if name == NEXT:
        validate_touch_preset(data)
        assert trace.events == ['click switch_next']
    else:
        with pytest.raises(ValueError, match=r'operations\[1\].data\[4\].*Previous'):
            validate_touch_preset(data)
        assert trace.events == ['key c']


@pytest.mark.parametrize(
    'middle', [{'op_name': SPECIAL}, {'op_name': BASIC}, guarded({'op_name': SPECIAL})]
)
def test_active_touch_suppresses_a_button(trace: Trace, middle: dict[str, Any]) -> None:
    trace.observe(PROMPT)
    actions = [{'op_name': f'{BASIC}-按下'}, middle, {'op_name': f'{BASIC}-松开'}]
    data = draft(*actions)
    original = deepcopy(data)
    validate_preset(data)
    trace.run(*actions)
    assert trace.events == ['down basic', 'up']
    with pytest.raises(ValueError, match=r'operations\[2\].*release'):
        validate_touch_preset(data)
    assert data == original


@pytest.mark.parametrize(
    'attack,button', [(BASIC, 'basic'), (SPECIAL, 'special_attack')]
)
def test_repeated_down_is_one_continuous_touch(
    trace: Trace, attack: str, button: str
) -> None:
    actions = [
        {'op_name': f'{attack}-按下'},
        {'op_name': '等待秒数', 'seconds': 0.01},
        {'op_name': f'{attack}-按下'},
        {'op_name': '等待秒数', 'seconds': 0.01},
        {'op_name': f'{attack}-松开'},
        {'op_name': NEXT},
        {'op_name': NEXT},
    ]
    validate_touch_preset(draft(*actions))
    trace.run(*actions)
    assert trace.events == [
        f'down {button}',
        'up',
        'click switch_next',
        'click switch_next',
    ]


def test_expanded_template_path_and_source_integrity(tmp_path: Path) -> None:
    state = tmp_path / 'config/auto_battle_state_handler/State.sample.yml'
    op = tmp_path / 'config/auto_battle_operation/Action.yml'
    for file in (state, op):
        file.parent.mkdir(parents=True)
    state.write_text(
        yaml.safe_dump(
            {
                'handlers': [
                    {
                        'sub_handlers': [
                            {'operations': [{'operation_template': 'Action'}]}
                        ]
                    }
                ]
            }
        ),
        encoding='utf-8',
    )
    op.write_text(
        yaml.safe_dump({'operations': [guarded({'op_name': PREVIOUS})]}),
        encoding='utf-8',
    )
    data = draft()
    data['scenes'][0]['handlers'] = [{'state_template': 'State'}]
    original = deepcopy(data)
    before = [file.read_bytes() for file in (state, op)]
    with pytest.raises(
        ValueError,
        match=r'scenes\[1\].handlers\[1\].sub_handlers\[1\].operations\[1\].data\[4\]',
    ):
        validate_touch_preset(data)
    assert data == original
    assert [file.read_bytes() for file in (state, op)] == before
    op.write_text(
        yaml.safe_dump({'operations': [guarded({'op_name': NEXT})]}), encoding='utf-8'
    )
    validate_touch_preset(data)


@pytest.mark.parametrize('variant', ['sample', 'merged'])
def test_remielle_exact_unverified_leaves(tmp_path: Path, variant: str) -> None:
    filename = f'{PRESET}.{variant}.yml'
    path = tmp_path / 'config/auto_battle' / filename
    path.parent.mkdir(parents=True)
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / 'config/auto_battle' / filename, path
    )
    raw = path.read_bytes()
    data = load_draft(PRESET)
    original = deepcopy(data)
    validate_preset(data)
    with pytest.raises(ValueError) as issue:
        validate_touch_preset(data)
    locations = [line.split(':', 1)[0] for line in str(issue.value).splitlines()]
    assert locations == [
        *(
            f'scenes[1].handlers[{branch}].sub_handlers[{slot}].operations[1]'
            for branch, count in ((1, 4), (2, 6))
            for slot in range(1, count + 1)
        ),
        'scenes[2].handlers[1].operations[1]',
        'scenes[3].handlers[1].sub_handlers[2].operations[11]',
        'scenes[3].handlers[1].sub_handlers[3].operations[1]',
        *(
            f'scenes[3].handlers[3].sub_handlers[2].sub_handlers[{slot}].operations[{action}]'
            for slot, action in enumerate((12, 3, 1), 1)
        ),
    ]
    assert data == original and path.read_bytes() == raw

    # Verify the remaining native inputs without altering any stored operation.
    def check_supported(handlers: list[dict[str, Any]]) -> int:
        count = 0
        for handler in handlers:
            if 'sub_handlers' in handler:
                count += check_supported(handler['sub_handlers'])
                continue
            actions = handler['operations']
            if any(op['op_name'] == ASSIST for op in actions):
                continue
            validate_touch_preset(draft(*actions))
            count += 1
        return count

    assert check_supported(data['scenes'][2]['handlers']) == 18


def test_remielle_two_next_attempts_then_phoenix_assist(trace: Trace) -> None:
    # The predicted team after the opener is Velina, Remielle, Phoenix.
    trace.run({'op_name': NEXT}, {'op_name': NEXT})
    assert trace.events == ['click switch_next', 'click switch_next']
    trace.observe(f'快速支援-{TEAM[1]}')
    trace.observe(PROMPT)
    trace.run({'op_name': ASSIST})
    assert trace.events[-1] == 'key c'


def test_declared_pair_does_not_constrain_detected_roster(trace: Trace) -> None:
    action = {'op_name': SWITCH, 'agent_name': TEAM[1]}
    data = draft(action)
    data['team_list'] = [TEAM[:2]]
    validate_preset(data)
    trace.battle.agent_context.team_info = TeamInfo([TEAM[0], TEAM[2], TEAM[1]])
    trace.run(action)
    assert trace.events == ['key c']
    with pytest.raises(ValueError, match='named switch'):
        validate_touch_preset(data)


def test_ready_reserve_preset_is_touch_valid() -> None:
    source = Path(__file__).resolve().parents[1] / 'config/combo_teams/remielle_ready_reserve.combo.yml'
    preset = compile_team_description(load_team_description(source))
    validate_preset(preset)
    validate_touch_preset(preset)
