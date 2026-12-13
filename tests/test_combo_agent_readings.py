"""Exercise native team observation grouping without a game or controller."""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import cv2
import numpy as np
import pytest

from one_dragon.base.screen.template_loader import TemplateLoader
from one_dragon.utils import os_utils
from zzz_od.auto_battle import auto_battle_agent_context as agents
from zzz_od.auto_battle.agent_state.agent_state_checker import (
    check_length_by_foreground_gray,
)
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.game_data.agent import AgentEnum, CommonAgentStateEnum

if TYPE_CHECKING:
    from cv2.typing import MatLike

    from one_dragon.base.conditional_operation.state_recorder import StateRecord
    from zzz_od.context.zzz_context import ZContext
    from zzz_od.game_data.agent import AgentStateDef

TEAM = [
    (member.value, None)
    for member in (AgentEnum.PHOENIX, AgentEnum.VELINA, AgentEnum.REMIELLE)
]
SLOTS = ('前台', '后台-1', '后台-2')
GROUPS = ('能量', '特殊技可用', '终结技可用')
ENERGY = CommonAgentStateEnum.ENERGY_31.value


@pytest.fixture
def battle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> AutoBattleContext:
    monkeypatch.setattr(agents.log, 'handlers', [caplog.handler])
    monkeypatch.setattr(agents.log, 'propagate', False)
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    ctx = SimpleNamespace(is_playcover_touch_ui=False, template_loader=TemplateLoader())
    ctx.auto_battle_context = AutoBattleContext(cast('ZContext', ctx))
    return ctx.auto_battle_context


@pytest.mark.parametrize(
    'size,missing', [(size, i) for size in (1, 2, 3) for i in range(3 * size)]
)
@pytest.mark.parametrize('fault', ['absent', 'none', 'exception'])
def test_missing_common_reading_keeps_its_slot(
    battle: AutoBattleContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    size: int,
    missing: int,
    fault: str,
) -> None:
    context = battle.agent_context
    names = [f'{slot}-{group}' for group in GROUPS for slot in SLOTS[:size]]
    values = {name: i + 1 for i, name in enumerate(names)}
    monkeypatch.setattr(context, '_check_agent_in_parallel', lambda _: TEAM[:size])
    screen = np.zeros((1, 1, 3), dtype=np.uint8)
    captured: list[list[StateRecord | None]] = []
    collect = context._check_agent_state_in_parallel

    def read(*, state_def: AgentStateDef, **_: object) -> int | None:
        if damaged and state_def.state_name == names[missing]:
            if fault == 'exception':
                raise RuntimeError('failed common reading')
            return None if fault == 'none' else -1
        return values.get(state_def.state_name, 0)

    def capture(
        image: MatLike, when: float, checks: list[agents.CheckAgentState]
    ) -> list[StateRecord | None]:
        records = collect(image, when, checks)
        captured.append(records)
        return records

    for way in agents._agent_state_check_method:
        monkeypatch.setitem(agents._agent_state_check_method, way, read)
    monkeypatch.setattr(context, '_check_agent_state_in_parallel', capture)

    for timestamp, damaged in ((100, False), (101, True), (102, False)):
        context.check_agent_related(screen, timestamp)
        expected = list(values.values())
        if damaged:
            expected[missing] = 0
        common = captured[-1][: len(names)]
        assert [record.state_name if record else None for record in common] == [
            name if value else None for name, value in zip(names, expected, strict=True)
        ]
        assert context.team_info.observed_at == timestamp
        team = context.team_info.agent_list
        assert [item.energy for item in team] == expected[:size]
        assert [item.special_ready for item in team] == list(
            map(bool, expected[size : 2 * size])
        )
        assert [item.ultimate_ready for item in team] == list(
            map(bool, expected[2 * size :])
        )
        record = battle.state_record_service.get_state_recorder
        for i, name in enumerate(names):
            state = record(name)
            if i < size:
                assert state.last_value == expected[i]
            assert state.last_record_time == (
                timestamp if i < size or expected[i] else 0
            )
        for index, name in ((size, '按键可用-特殊攻击'), (2 * size, '按键可用-终结技')):
            assert record(name).last_record_time == (
                timestamp if expected[index] else 0
            )
        assert record('菲欧妮-燔焰').last_record_time == timestamp
        assert record('菲欧妮-燔焰').last_value == 0
        assert record('前台-血量扣减').last_record_time == -1
    errors = [item for item in caplog.records if item.levelname == 'ERROR']
    assert len(errors) == int(fault == 'exception')
    if errors:
        assert 'failed common reading' in caplog.text


def test_missing_optional_resources_are_omitted_after_grouping(
    battle: AutoBattleContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = battle.agent_context

    def read(*, state_def: AgentStateDef, **_: object) -> int:
        if state_def.state_name == '菲欧妮-升变':
            raise RuntimeError('failed optional reading')
        return {
            '菲欧妮-燔焰': 0,
            '维琳娜-风华': 41,
            '蕾米埃尔-虚曜': 3,
            '格挡-破碎': 0,
        }.get(state_def.state_name, -1)

    for way in agents._agent_state_check_method:
        monkeypatch.setitem(agents._agent_state_check_method, way, read)
    energy, special, ultimate, other = context._check_all_agent_state(
        np.zeros((1, 1, 3), dtype=np.uint8), 100, TEAM
    )
    assert energy == special == ultimate == [None] * 3
    assert [(item.state_name, item.value, item.is_clear) for item in other] == [
        ('菲欧妮-燔焰', 0, False),
        ('维琳娜-风华', 41, False),
        ('蕾米埃尔-虚曜', 3, False),
        ('格挡-破碎', 0, True),
    ]
    assert 'failed optional reading' in caplog.text


def test_missing_energy_template_produces_no_measurement(
    battle: AutoBattleContext,
) -> None:
    screen = np.full((1080, 1920, 3), 255, dtype=np.uint8)
    reading = battle.agent_context._check_agent_state(
        screen, 100, agents.CheckAgentState(ENERGY)
    )
    assert reading is None


@pytest.fixture
def templates(tmp_path: Path, battle: AutoBattleContext) -> TemplateLoader:
    for path in ('assets/template/agent_state', 'assets/template/battle/btn_special_attack_playcover'):
        shutil.copytree(Path(__file__).resolve().parents[1] / path, tmp_path / path)
    return battle.ctx.template_loader


@pytest.mark.filterwarnings('error::RuntimeWarning')
def test_gray_bar_distinguishes_unavailable_from_measured_zero(
    battle: AutoBattleContext, templates: TemplateLoader
) -> None:
    screen = np.full((1080, 1920, 3), 45, dtype=np.uint8)
    rect = templates.get_template(
        'agent_state', ENERGY.template_id
    ).get_template_rect_by_point()
    crop = screen[rect.y1 : rect.y2, rect.x1 : rect.x2]
    assert check_length_by_foreground_gray(battle.ctx, screen, ENERGY) == 0
    crop[:] = 255
    assert check_length_by_foreground_gray(battle.ctx, screen, ENERGY) == 120
    crop[:] = 0
    crop[:, :2] = [255, 255, 255]
    crop[:, 2:4] = [45, 45, 45]
    assert check_length_by_foreground_gray(battle.ctx, screen, ENERGY) == 60
    crop[:] = 0
    assert check_length_by_foreground_gray(battle.ctx, screen, ENERGY) == -1
    assert check_length_by_foreground_gray(battle.ctx, screen[:1], ENERGY) == -1


@pytest.mark.filterwarnings('error::RuntimeWarning')
def test_dark_energy_crop_cannot_give_phoenix_velinas_special(
    battle: AutoBattleContext,
    templates: TemplateLoader,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = battle.agent_context
    monkeypatch.setattr(context, '_check_agent_in_parallel', lambda _: TEAM)
    screen = np.full((1080, 1920, 3), 45, dtype=np.uint8)

    def paint(template: str, gray: int) -> None:
        rect = templates.get_template(
            'agent_state', template
        ).get_template_rect_by_point()
        screen[rect.y1 : rect.y2, rect.x1 : rect.x2] = gray

    paint('energy_3_2', 255)
    record = battle.state_record_service.get_state_recorder
    for timestamp, gray in enumerate((45, 255, 0, 255), start=100):
        paint('energy_3_1', gray)
        context.check_agent_related(screen, timestamp)
        assert context.team_info.observed_at == timestamp
        assert [i.energy for i in context.team_info.agent_list] == [
            120 if gray == 255 else 0,
            120,
            0,
        ]
        assert [i.special_ready for i in context.team_info.agent_list] == [
            False,
            True,
            False,
        ]
        assert record('按键可用-特殊攻击').last_record_time < 1
        assert record('菲欧妮-特殊技可用').last_record_time < 1
        assert record('维琳娜-特殊技可用').last_record_time == timestamp
        assert record('蕾米埃尔-虚曜').last_record_time == timestamp
    assert not [item for item in caplog.records if item.levelname == 'ERROR']


@pytest.fixture
def touch_special_screen(templates: TemplateLoader) -> MatLike:
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    template = templates.get_template('battle', 'btn_special_attack_playcover')
    screen[841:960, 1372:1478] = cv2.resize(template.raw, (106, 119), interpolation=cv2.INTER_AREA)
    return screen


@pytest.mark.parametrize(
    'variant',
    [
        'ready', 'missing', 'grey', 'dim', 'purple', 'occluded',
        'cooldown-number', 'cooldown-sector', 'misplaced',
        'btn_normal_attack_playcover', 'btn_ban_special_attack',
    ],
)
def test_playcover_front_special_requires_enabled_icon(
    battle: AutoBattleContext, touch_special_screen: MatLike, variant: str,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    button = touch_special_screen[841:960, 1372:1478]
    if variant == 'missing':
        button[:] = 0
    elif variant == 'grey':
        button[:] = cv2.cvtColor(cv2.cvtColor(button, cv2.COLOR_RGB2GRAY), cv2.COLOR_GRAY2RGB)
    elif variant == 'dim':
        button[:] = (button * 0.90).astype(np.uint8)
    elif variant == 'purple':
        button[:] = (103, 61, 190)
    elif variant == 'occluded':
        button[60:, 25:85] = (105, 15, 100)
    elif variant == 'cooldown-number':
        cv2.putText(touch_special_screen, '3', (1416, 913), cv2.FONT_HERSHEY_DUPLEX,
                    0.7, (245, 245, 245), 2, cv2.LINE_AA)
    elif variant == 'cooldown-sector':
        sector = np.zeros(button.shape[:2], dtype=np.uint8)
        cv2.ellipse(sector, (53, 59), (53, 59), 0, -35, 27, 255, -1)
        button[sector > 0] //= 2
    elif variant == 'misplaced':
        touch_special_screen[841:960, 1530:1636] = button
        button[:] = 0
    elif variant.startswith('btn_'):
        path = Path(__file__).resolve().parents[1] / 'assets/template/battle' / variant / 'raw.png'
        unrelated = cv2.cvtColor(cv2.imread(str(path)), cv2.COLOR_BGR2RGB)
        button[:] = cv2.resize(unrelated, (106, 119), interpolation=cv2.INTER_AREA)

    reading = battle.agent_context._check_agent_state(
        touch_special_screen, 100, agents.CheckAgentState(CommonAgentStateEnum.SPECIAL_31.value),
    )
    assert reading is not None
    assert reading.value == int(variant == 'ready')


@pytest.mark.parametrize('team_size', [1, 2, 3])
def test_front_special_uses_playcover_icon_and_preserves_reserves(
    battle: AutoBattleContext, templates: TemplateLoader, touch_special_screen: MatLike,
    monkeypatch: pytest.MonkeyPatch, team_size: int,
) -> None:
    context = battle.agent_context
    monkeypatch.setattr(context, '_check_agent_in_parallel', lambda _: TEAM[:team_size])
    desktop = touch_special_screen.copy()
    desktop[833:981, 1350:1498] = 0

    def paint(screen: MatLike, template_id: str) -> None:
        rect = templates.get_template('agent_state', template_id).get_template_rect_by_point()
        screen[rect.y1:rect.y2, rect.x1:rect.x2] = 255

    paint(desktop, 'special_3_1')
    if team_size > 1:
        reserve = 'energy_2_2' if team_size == 2 else 'energy_3_2'
        paint(desktop, reserve)
        paint(touch_special_screen, reserve)

    recorder = battle.state_record_service.get_state_recorder
    for timestamp, playcover, screen, front_ready in (
        (100, False, desktop, True),
        (101, False, touch_special_screen, False),
        (102, True, touch_special_screen, True),
        (103, True, desktop, False),
    ):
        battle.ctx.is_playcover_touch_ui = playcover
        context.check_agent_related(screen, timestamp)
        assert context.team_info.observed_at == timestamp
        assert [agent.special_ready for agent in context.team_info.agent_list] == [
            front_ready, True, False,
        ][:team_size]
        assert recorder('菲欧妮-特殊技可用').last_record_time == (timestamp if front_ready else 0)
        assert recorder('按键可用-特殊攻击').last_record_time == (timestamp if front_ready else 0)
        if team_size > 1:
            assert recorder('维琳娜-特殊技可用').last_record_time == timestamp
