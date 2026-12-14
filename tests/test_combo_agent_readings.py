"""Exercise native team observation grouping without a game or controller."""

from __future__ import annotations

import shutil
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import cv2
import numpy as np
import pytest

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.geometry.rectangle import Rect
from one_dragon.base.screen.template_loader import TemplateLoader
from one_dragon.utils import os_utils
from zzz_od.auto_battle import auto_battle_agent_context as agents
from zzz_od.auto_battle.agent_state.agent_state_checker import (
    PlayCoverSpecialTrace,
    check_length_by_foreground_gray,
    check_playcover_front_special,
)
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.controller import zzz_pc_controller
from zzz_od.game_data.agent import AgentEnum, CommonAgentStateEnum

if TYPE_CHECKING:
    from cv2.typing import MatLike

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


@pytest.mark.parametrize('palette', [(152, 148, 246), (146, 119, 230), (150, 60, 252)])
@pytest.mark.parametrize('lit_count', [0, 1, 2, 3])
@pytest.mark.parametrize('slot', [2, 3])
def test_playcover_reserve_voidflare_counts_only_filled_pips(
    battle: AutoBattleContext, templates: TemplateLoader, palette: tuple[int, int, int], lit_count: int, slot: int,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_voidflare')
    template = templates.get_template('agent_state', f'remielle_voidflare_3_{slot}')
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    bright = cv2.cvtColor(np.asarray([[palette]], dtype=np.uint8), cv2.COLOR_HSV2RGB)[0, 0]
    gray_blue = cv2.cvtColor(np.asarray([[(110, 26, 220)]], dtype=np.uint8), cv2.COLOR_HSV2RGB)[0, 0]
    for index, (start, end) in enumerate(zip(template.point_list[::2], template.point_list[1::2], strict=True)):
        screen[start.y:end.y + 1, start.x:end.x + 1] = bright if index < lit_count else gray_blue
        screen[end.y, end.x] = bright  # One matching pixel is insufficient on its own.
    gap = template.point_list[1].x + 2
    screen[103:107, gap:gap + 3] = bright  # Reflections between the configured pips do not count.

    reading = battle.agent_context._check_agent_state(screen, 100, agents.CheckAgentState(state, 3, slot))
    assert reading is not None and reading.value == lit_count and reading.trigger_time == 100


@pytest.mark.parametrize('slot', [1, 2, 3])
def test_playcover_voidflare_palette_does_not_affect_native_reading(
    battle: AutoBattleContext, templates: TemplateLoader, slot: int,
) -> None:
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_voidflare')
    for hsv, expected in (((152, 148, 246), 0), ((150, 60, 252), 1)):
        screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
        start, end, *_ = templates.get_template('agent_state', f'remielle_voidflare_3_{slot}').point_list
        screen[start.y:end.y, start.x:end.x] = cv2.cvtColor(np.asarray([[hsv]], dtype=np.uint8), cv2.COLOR_HSV2RGB)[0, 0]
        reading = battle.agent_context._check_agent_state(screen, 100, agents.CheckAgentState(state, 3, slot))
        assert reading is not None and reading.value == expected


@pytest.mark.parametrize('palette', [(144, 108, 244), (152, 150, 255)], ids=['raw', 'srgb'])
@pytest.mark.parametrize('lit_count', [0, 1, 2, 3])
def test_playcover_front_voidflare_counts_pip_cores(
    battle: AutoBattleContext, templates: TemplateLoader, palette: tuple[int, int, int], lit_count: int,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_voidflare')
    template = templates.get_template('agent_state', 'remielle_voidflare_3_1')
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    colors = cv2.cvtColor(np.array([[palette, (115, 65, 60)]], dtype=np.uint8), cv2.COLOR_HSV2RGB)[0]
    for index, (start, end) in enumerate(zip(template.point_list[::2], template.point_list[1::2], strict=True)):
        screen[start.y:end.y + 1, start.x:end.x + 1] = colors[int(index >= lit_count)]
    reading = battle.agent_context._check_agent_state(screen, 100, agents.CheckAgentState(state, 3, 1))
    assert reading is not None and not reading.is_clear and reading.value == lit_count


@pytest.mark.parametrize('obscured', [False, True], ids=['five-fragments', 'missing'])
def test_playcover_front_voidflare_rejects_fragments_and_missing_hud(
    battle: AutoBattleContext, templates: TemplateLoader, obscured: bool,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_voidflare')
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    if not obscured:
        color = cv2.cvtColor(np.array([[(150, 65, 237)]], dtype=np.uint8), cv2.COLOR_HSV2RGB)[0, 0]
        screen[133, [159, 167, 176, 184, 191]] = color
        assert agents.agent_state_checker.check_cnt_by_color_range(battle.ctx, screen, state, 3, 1) == 5
    reading = battle.agent_context._check_agent_state(screen, 100, agents.CheckAgentState(state, 3, 1))
    assert reading is not None and reading.is_clear and reading.trigger_time == 100


def test_missing_playcover_reserve_voidflare_template_publishes_no_reading(battle: AutoBattleContext) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_voidflare')
    reading = battle.agent_context._check_agent_state(
        np.zeros((1080, 1920, 3), dtype=np.uint8), 100, agents.CheckAgentState(state, 3, 3),
    )
    assert reading is None


def test_unreadable_first_reserve_voidflare_clears_the_previous_slot_value(battle: AutoBattleContext) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_voidflare')
    service = battle.state_record_service
    service.update_state(StateRecord(state.state_name, 99.9, 1))
    reading = battle.agent_context._check_agent_state(
        np.zeros((1080, 1920, 3), dtype=np.uint8), 100, agents.CheckAgentState(state, 3, 2),
    )
    assert reading is not None and reading.is_clear and reading.trigger_time == 100
    service.update_state(reading)
    assert service.get_state_recorder(state.state_name).last_record_time == 0


def first_reserve_radiance_hsv(columns: int, fill: tuple[int, int, int]) -> np.ndarray:
    """Build the measured slot-2 strip and the two outer rims."""
    hsv = np.full((1, 47, 3), (122, 53, 62), dtype=np.uint8)
    hsv[:, 0], hsv[:, 1] = (106, 13, 212), (108, 11, 120)
    hsv[:, 2] = (90, 5, 52)
    hsv[:, 3:2 + columns] = fill
    hsv[:, 43:47] = ((117, 38, 67), (110, 22, 177), (103, 17, 242), (104, 16, 237))
    return hsv


@pytest.mark.parametrize('color', [(150, 10, 247), (143, 18, 246)])
@pytest.mark.parametrize(('columns', 'expected'), [(0, 0), (3, 7), (30, 73), (31, 75), (39, 95)])
def test_playcover_first_reserve_radiance_uses_its_outer_rims(
    battle: AutoBattleContext, templates: TemplateLoader, color: tuple[int, int, int], columns: int, expected: int,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_floating_radiance')
    rect = templates.get_template('agent_state', 'remielle_floating_radiance_3_2').get_template_rect_by_point()
    hsv = first_reserve_radiance_hsv(columns, color)
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    screen[rect.y1:rect.y2, rect.x1 - 2:rect.x2 + 4] = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)
    reading = battle.agent_context._check_agent_state(screen, 100, agents.CheckAgentState(state, 3, 2))
    assert reading is not None and not reading.is_clear and reading.value == expected


@pytest.mark.parametrize('case', ['missing_left', 'missing_right', 'borderline', 'unfilled_wrong_slot'])
def test_unreadable_first_reserve_radiance_clears_old_zero(
    battle: AutoBattleContext, templates: TemplateLoader, case: str,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_floating_radiance')
    slot = 3 if case == 'unfilled_wrong_slot' else 2
    rect = templates.get_template('agent_state', f'remielle_floating_radiance_3_{slot}').get_template_rect_by_point()
    hsv = first_reserve_radiance_hsv(0, (150, 10, 247))
    if case == 'missing_left':
        hsv[:, :3] = 0
    elif case == 'missing_right':
        hsv[:, -4:] = 0
    elif case == 'borderline':
        hsv[0, 3] = (150, 15, 203)
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    screen[rect.y1:rect.y2, rect.x1 - 2:rect.x2 + 4] = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)
    recorder = battle.state_record_service.get_state_recorder(state.state_name)
    battle.state_record_service.update_state(StateRecord(state.state_name, 99.9, 0))
    assert recorder.last_record_time == 99.9
    reading = battle.agent_context._check_agent_state(screen, 100, agents.CheckAgentState(state, 3, 2))
    assert reading is not None and reading.is_clear and reading.trigger_time == 100
    battle.state_record_service.update_state(reading)
    assert recorder.last_record_time == 0


@pytest.mark.parametrize('palette', [(150, 53, 247), (143, 45, 244)])
@pytest.mark.parametrize(('columns', 'expected'), [(0, 0), (4, 9), (16, 39), (30, 73), (31, 75), (39, 95)])
def test_playcover_reserve_radiance_measures_empty_and_partial_fill(
    battle: AutoBattleContext, templates: TemplateLoader, palette: tuple[int, int, int], columns: int, expected: int,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_floating_radiance')
    rect = templates.get_template('agent_state', 'remielle_floating_radiance_3_3').get_template_rect_by_point()
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    hsv = np.full((1, rect.width, 3), (122, 53, 62), dtype=np.uint8)
    hsv[:, :columns] = palette
    hsv[:, -1] = (115, 29, 113)
    screen[rect.y1:rect.y2, rect.x1:rect.x2] = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)
    reading = battle.agent_context._check_agent_state(screen, 100, agents.CheckAgentState(state, 3, 3))
    assert reading is not None and not reading.is_clear and reading.value == expected


@pytest.mark.parametrize('case', ['missing', 'occluded', 'misplaced', 'isolated_light', 'obscured_tail'])
def test_ambiguous_playcover_radiance_does_not_keep_previous_depletion(
    battle: AutoBattleContext, templates: TemplateLoader, case: str,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    state = next(state for state in AgentEnum.REMIELLE.value.state_list if state.template_id == 'remielle_floating_radiance')
    template = templates.get_template('agent_state', 'remielle_floating_radiance_3_3')
    rect = template.get_template_rect_by_point()
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    hsv = np.full((1, rect.width, 3), (122, 53, 62), dtype=np.uint8)
    hsv[:, -1] = (115, 29, 113)
    if case == 'occluded':
        hsv[:, :4] = 0
    elif case == 'isolated_light':
        hsv[:, 10] = (150, 53, 247)
    elif case == 'obscured_tail':
        hsv[:, :16] = (150, 53, 247)
        hsv[:, 26:35] = (0, 30, 230)
    if case == 'misplaced':
        rect = templates.get_template('agent_state', 'remielle_floating_radiance_3_2').get_template_rect_by_point()
        hsv = hsv[:, :rect.width]
    if case != 'missing':
        screen[rect.y1:rect.y2, rect.x1:rect.x1 + hsv.shape[1]] = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)

    service = battle.state_record_service
    service.update_state(StateRecord(state.state_name, 99.9, 0))
    assert service.get_state_recorder(state.state_name).last_record_time == 99.9
    reading = battle.agent_context._check_agent_state(screen, 100, agents.CheckAgentState(state, 3, 3))
    assert reading is not None and reading.is_clear and reading.trigger_time == 100
    service.update_state(reading)
    assert service.get_state_recorder(state.state_name).last_record_time == 0


def test_phoenix_trace_includes_the_current_entry_resources_when_enabled(
    battle: AutoBattleContext, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    context = battle.agent_context
    battle.ctx.is_playcover_touch_ui = True
    monkeypatch.setattr(context, '_check_agent_in_parallel', lambda _: TEAM)

    def read(_screen: MatLike, captured_at: float, *_: object) -> tuple[list, list, list, list[StateRecord]]:
        return [], [], [], [
            StateRecord('蕾米埃尔-虚曜', captured_at, 1),
            StateRecord('蕾米埃尔-浮晖', captured_at, 0),
            StateRecord('菲欧妮-燔焰', captured_at, 112),
        ]

    monkeypatch.setattr(context, '_check_all_agent_state', read)
    screen = np.zeros((1, 1, 3), dtype=np.uint8)
    monkeypatch.delenv('OD_PLAYCOVER_TRACE', raising=False)
    context.check_agent_related(screen, 100)
    assert context.trace_hud_fields(100)['captured_at'] is None
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    context.check_agent_related(screen, 101)
    trace = context.trace_hud_fields(101.25)
    assert (trace['age_ms'], trace['voidflare'], trace['radiance'], trace['pyre'], trace['ascension']) == (
        250, 1, 0, 112, None,
    )
    assert 'radiance=0 pyre=112 ascension=None' in caplog.text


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


def _synthetic_managed_rgb(button: MatLike) -> MatLike:
    """Simulate the observed saturation shift on shipped artwork without game crops."""
    return cv2.transform(button, np.array([
        [1.65, -1.19, 0.16, 2.27],
        [-0.15, 0.82, 0.13, 0.88],
        [0.02, -0.21, 1.13, -0.71],
    ]))


@pytest.mark.parametrize('managed_rgb', [False, True], ids=['template-rgb', 'managed-rgb'])
@pytest.mark.parametrize(
    'variant',
    [
        'ready', 'missing', 'grey', 'dim', 'purple', 'occluded',
        'cooldown-number', 'cooldown-sector', 'misplaced', 'red-ink-dimmed', 'blue-ink-dimmed',
        'btn_normal_attack_playcover', 'btn_ban_special_attack',
    ],
)
def test_playcover_front_special_requires_enabled_icon(
    battle: AutoBattleContext, touch_special_screen: MatLike, variant: str, managed_rgb: bool,
) -> None:
    battle.ctx.is_playcover_touch_ui = True
    button = touch_special_screen[841:960, 1372:1478]
    red, _, blue = button.astype(np.int16).transpose(2, 0, 1)
    if managed_rgb:
        button[:] = _synthetic_managed_rgb(button)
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
    elif variant == 'red-ink-dimmed':
        pixels = (red >= 186) & (red - blue >= 90)
        button[pixels] = (button[pixels] * 0.85).astype(np.uint8)
    elif variant == 'blue-ink-dimmed':
        pixels = (blue >= 195) & (blue - red >= 60)
        button[pixels] = (button[pixels] * 0.85).astype(np.uint8)
    elif variant.startswith('btn_'):
        path = Path(__file__).resolve().parents[1] / 'assets/template/battle' / variant / 'raw.png'
        unrelated = cv2.cvtColor(cv2.imread(str(path)), cv2.COLOR_BGR2RGB)
        button[:] = cv2.resize(unrelated, (106, 119), interpolation=cv2.INTER_AREA)
        if managed_rgb:
            button[:] = _synthetic_managed_rgb(button)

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


@pytest.mark.parametrize('variant,decision,value', [
    ('ready', 'ready', 1),
    ('dim', 'color_below_threshold', 0),
    ('empty', 'no_finite_shape_score', 0),
    ('misplaced', 'shape_below_threshold', 0),
    ('cropped_frame', 'roi_outside_frame', 0),
    ('missing_template', 'template_unavailable', 0),
])
def test_special_trace_explains_the_existing_detector_result(
    battle: AutoBattleContext, touch_special_screen: MatLike, monkeypatch: pytest.MonkeyPatch,
    variant: str, decision: str, value: int,
) -> None:
    button = touch_special_screen[841:960, 1372:1478]
    if variant == 'dim':
        button[:] = (button * 0.90).astype(np.uint8)
    elif variant == 'empty':
        button[:] = 0
    elif variant == 'misplaced':
        touch_special_screen[841:960, 1397:1503] = button.copy()
        touch_special_screen[841:960, 1372:1397] = 0
    elif variant == 'cropped_frame':
        touch_special_screen = touch_special_screen[:960]
    elif variant == 'missing_template':
        monkeypatch.setattr(battle.ctx.template_loader, 'get_template', lambda *_: None)

    trace = PlayCoverSpecialTrace()
    assert check_playcover_front_special(battle.ctx, touch_special_screen, trace) == value
    assert check_playcover_front_special(battle.ctx, touch_special_screen) == value
    assert trace.fields['decision'] == decision
    assert trace.fields['roi'] == (1350, 833, 1498, 981)
    assert trace.fields['thresholds'] == (0.95, 0.97, 0.95)
    if variant in ('ready', 'dim'):
        assert trace.fields['candidate'] == (1372, 841)
        assert 'color_score' in trace.fields
        assert 'glyph_score' in trace.fields
    if variant == 'misplaced':
        assert trace.fields['shape_score'] < 0.95
    if variant == 'missing_template':
        assert trace.fields['template_rgb'] is trace.fields['template_mask'] is None


def test_special_trace_follows_the_published_front_and_bounds_crop_capture(
    battle: AutoBattleContext, touch_special_screen: MatLike, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    context = battle.agent_context
    controller = zzz_pc_controller.ZPcController.__new__(zzz_pc_controller.ZPcController)
    controller.touch_ui_enabled = True
    viewport = Rect(100, 128, 1271, 717)
    controller.game_win = SimpleNamespace(
        is_win_active=True, win_rect=viewport,
        get_win=lambda: SimpleNamespace(window_id=42, owner_pid=99),
    )
    controller.screenshot_controller = SimpleNamespace(
        take_mac_capture_trace=lambda: {'backend': 'screen_capture_kit', 'source_size_px': (2342, 1234)},
        take_mac_capture_viewport=lambda: (42, viewport),
    )
    controller.screenshot_method = 'auto'
    controller._special_capture_traces = deque(maxlen=8)
    controller._combat_capture_viewports = deque(maxlen=8)
    battle.ctx.controller = controller
    monkeypatch.setattr(zzz_pc_controller, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(context, '_check_agent_in_parallel', lambda _: [TEAM[1], TEAM[0], TEAM[2]])
    monkeypatch.setattr(context, '_normalize_playcover_hud', lambda frame: frame.copy())
    monkeypatch.setattr(context, '_check_agent_interval', 0)
    monkeypatch.setattr(agents.tempfile, 'mkdtemp', lambda **_: str(tmp_path))
    monkeypatch.delenv('OD_PLAYCOVER_TRACE', raising=False)
    monkeypatch.setenv('OD_PLAYCOVER_SPECIAL_CROPS', '1')

    battle.ctx.is_playcover_touch_ui = True
    context.check_agent_related(controller.fill_uid_black(touch_special_screen), 100.0)
    assert 'special_evaluation' not in caplog.text
    assert not list(tmp_path.glob('special-*.png'))
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    monkeypatch.delenv('OD_PLAYCOVER_SPECIAL_CROPS')
    frame = controller.fill_uid_black(touch_special_screen)
    assert controller.special_capture_trace(frame.copy()) is None
    assert controller.combat_prompt_viewport(frame) == (42, 99, viewport)
    assert controller.combat_prompt_viewport(frame.copy()) is None
    controller.game_win.win_rect = Rect(101, 128, 1272, 717)
    assert controller.combat_prompt_viewport(frame) is None
    controller.game_win.win_rect = viewport
    context.check_agent_related(frame, 101.0)
    context.check_agent_related(frame, 101.25)
    messages = [message for message in caplog.messages if 'special_evaluation' in message]
    assert len(messages) == 1
    assert "captured_at=101.0" in messages[0]
    assert "'backend': 'screen_capture_kit'" in messages[0]
    assert "route='playcover'" in messages[0]
    assert 'detected=1 published=True' in messages[0]
    assert 'crop_path=None' in messages[0]
    assert not list(tmp_path.glob('special-*.png'))

    monkeypatch.setenv('OD_PLAYCOVER_SPECIAL_CROPS', '1')
    for timestamp in range(102, 110):
        context.check_agent_related(frame, float(timestamp))
    paths = list(tmp_path.glob('special-*.png'))
    assert len(paths) == 6
    assert all(np.array_equal(
        cv2.cvtColor(cv2.imread(str(path)), cv2.COLOR_BGR2RGB), frame[833:981, 1350:1498],
    ) for path in paths)

    blank = controller.fill_uid_black(np.zeros_like(touch_special_screen))
    context.check_agent_related(blank, 110.0)
    assert any(
        'detected=0 published=False' in message and "decision='no_finite_shape_score'" in message
        for message in caplog.messages if 'special_evaluation' in message
    )
    battle.ctx.is_playcover_touch_ui = False
    context.check_agent_related(frame, 111.0)
    assert any("route='desktop'" in message for message in caplog.messages if 'special_evaluation' in message)
