from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import numpy as np
import pytest
import yaml

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.utils import os_utils
from zzz_od.auto_battle import auto_battle_agent_context
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.game_data.agent import AgentEnum

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext


NOW = 1_797_129_416.306
FRONT = '前台-维琳娜'
RESERVES = ('后台-1-蕾米埃尔', '后台-2-菲欧妮')
WINDBLOOM = '维琳娜-风华'
SPECIAL = '维琳娜-特殊技可用'
SECOND_EX = '自定义-Second EX attempted'


@pytest.fixture
def battle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AutoBattleContext:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    folder = tmp_path / 'config' / 'auto_battle'
    folder.mkdir(parents=True)
    parent = ' & '.join(f'[{name}, 0, 0.45]' for name in (FRONT, *RESERVES))
    config = {
        'fallback_attack_enabled': False,
        'scenes': [{
            'handlers': [{
                'debug_name': 'Velina',
                'states': f'{parent} & [{WINDBLOOM}, 0, 0.45]{{0, 135}}',
                'sub_handlers': [{
                    'debug_name': 'Eye of the Storm',
                    'states': f'[{WINDBLOOM}, 0, 0.45]{{90, 135}}',
                    'operations': [{'op_name': '等待秒数', 'seconds': 0.1}],
                }, {
                    'debug_name': 'Build second Windbloom stage',
                    'states': f'[{WINDBLOOM}, 0, 0.45]{{45, 89}}'
                              f' & [{SPECIAL}, 0, 0.45] & ![{SECOND_EX}, 0, 999999]',
                    'operations': [{'op_name': '按键-特殊攻击'}],
                }],
            }],
        }],
    }
    (folder / 'Readiness replay.yml').write_text(yaml.safe_dump(config), encoding='utf-8')
    context = cast('ZContext', SimpleNamespace(is_playcover_touch_ui=True))
    battle = AutoBattleContext(context)
    context.auto_battle_context = battle
    op = AutoBattleOperator(battle, 'auto_battle', 'Readiness replay', read_from_merged=False)
    op.init()
    battle.auto_op = op
    battle.state_record_service.started_at = NOW - 10
    return battle


@pytest.mark.parametrize(
    ('ready', 'age', 'flag_set', 'lineup_age', 'expected'),
    [
        (None, 0.1, False, 0.1, False),
        (False, 0.1, False, 0.1, False),
        (True, 0.7, False, 0.1, False),
        (True, 0.1, True, 0.1, False),
        (True, 0.1, False, 1.115, False),
        (True, 0.1, False, 0.1, True),
    ],
    ids=['missing', 'false', 'stale', 'flag-set', 'stale-lineup', 'ready-flag-unset'],
)
def test_velina_miss_trace_preserves_native_match(
    battle: AutoBattleContext, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ready: bool | None, age: float, flag_set: bool, lineup_age: float, expected: bool,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    op = battle.auto_op
    service = battle.state_record_service
    service.batch_update_states([
        *(StateRecord(name, NOW - lineup_age) for name in (FRONT, *RESERVES)),
        StateRecord(WINDBLOOM, NOW - lineup_age, 46),
    ])
    if ready is not None:
        service.update_state(StateRecord(SPECIAL, NOW - age, is_clear=not ready))
    if flag_set:
        service.update_state(StateRecord(SECOND_EX, NOW - 4))

    match, idle = op._match_scene(op.normal_scene, NOW)
    assert idle is not expected
    misses = [m for m in caplog.messages if m.startswith('PlayCover trace velina_rule_miss ')]
    if expected:
        assert match is not None and 'Build second Windbloom stage' in match.expr_display
        assert misses == []
        return
    assert match is None
    assert len(misses) == 1
    assert f'special_accepted={ready}' in misses[0]
    assert f'special_accepted_age_ms={None if ready is None else round(age * 1000)}' in misses[0]
    assert f"'{SECOND_EX}': {(0, 4000) if flag_set else (None, None)}" in misses[0]
    assert f"'{WINDBLOOM}': (46, {round(lineup_age * 1000)})" in misses[0]
    assert f"'Velina': {lineup_age < 0.45}" in misses[0]
    assert "'Build second Windbloom stage': False" in misses[0]

    op._match_scene(op.normal_scene, NOW + 0.02)
    assert sum(m.startswith('PlayCover trace velina_rule_miss ') for m in caplog.messages) == 1


def test_unchanged_velina_observations_report_publication_without_flooding(
    battle: AutoBattleContext, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    agent_context = battle.agent_context
    monkeypatch.setattr(agent_context, '_check_agent_interval', 0)
    monkeypatch.setattr(
        auto_battle_agent_context, 'time', SimpleNamespace(time=lambda: NOW + 5)
    )
    agents = [(entry.value, None) for entry in (AgentEnum.VELINA, AgentEnum.REMIELLE, AgentEnum.PHOENIX)]
    monkeypatch.setattr(agent_context, '_check_agent_in_parallel', lambda _: agents)
    screen = np.zeros((32, 32, 3), dtype=np.uint8)

    def observe(offset: float, special: int | None) -> None:
        captured_at = NOW + offset
        monkeypatch.setattr(
            agent_context, '_check_all_agent_state', lambda *_: (
                [], [StateRecord(SPECIAL, captured_at, special) if special is not None else None],
                [], [StateRecord(WINDBLOOM, captured_at, 46)],
            ),
        )
        agent_context.check_agent_related(screen, captured_at)

    monkeypatch.delenv('OD_PLAYCOVER_TRACE', raising=False)
    observe(0, None)
    op = battle.auto_op
    assert op._match_scene(op.normal_scene, NOW + 0.1) == (None, True)
    assert not any(line.startswith('PlayCover trace ') for line in caplog.messages)

    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    battle.state_record_service.started_at = NOW + 0.08
    observe(0.05, 1)
    observe(0.1, None)
    observe(0.2, 0)
    observe(0.4, 0)
    observe(2.3, 0)
    observe(2.4, 1)
    hud = [line for line in caplog.messages if line.startswith('PlayCover trace hud_observed ')]
    assert len(hud) == 4
    assert 'special_detected=None special_published=False' in hud[0]
    assert all('special_detected=False special_published=False' in line for line in hud[1:3])
    assert f'captured_at={NOW + 2.3}' in hud[2]
    assert 'special_detected=True special_published=True' in hud[3]
    match, idle = op._match_scene(op.normal_scene, NOW + 2.41)
    assert match is not None and not idle
