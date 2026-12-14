"""Verify declarative team combo compilation, Remielle parity, and a second resource team."""

from __future__ import annotations

import hashlib
import time
from copy import deepcopy
from pathlib import Path
from threading import Event

import pytest
import yaml
from test_combo_hid_submission import Pipe
from test_combo_switch_confirmation import frame, match
from test_combo_touch import TEAM, Trace
from test_combo_touch_cancel import prepare_mouse

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.geometry.point import Point
from one_dragon.base.geometry.rectangle import Rect
from one_dragon.base.screen.template_loader import TemplateLoader
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.remielle_automatic import (
    GUIDE_NAME,
    GUIDE_SHA256,
    derive_automatic_rotation,
)
from zzz_od.application.battle_assistant.combo_editor.rules import validate_preset
from zzz_od.application.battle_assistant.combo_editor.simulation import Preview
from zzz_od.application.battle_assistant.combo_editor.storage import (
    load_draft,
    save_new,
)
from zzz_od.application.battle_assistant.combo_editor.team_generator import (
    HOLD_IN_PROGRESS_FLAG,
    OPENER_COMPLETED_FLAG,
    compile_team_description,
    list_team_signals,
    load_team_description,
)
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle.atomic_op import btn_common
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_agent_context import TeamInfo
from zzz_od.auto_battle.auto_battle_dodge_context import YoloStateEventEnum
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle
from zzz_od.auto_battle.playcover_prompts import (
    PROMPT_CONFIRM_SECONDS,
    PromptAction,
    PromptSample,
    PromptTarget,
)
from zzz_od.game_data.agent import AgentEnum

ROOT = Path(__file__).resolve().parents[1]
TEAMS_DIR = ROOT / 'config' / 'combo_teams'
REMIELLE_DESC = TEAMS_DIR / 'remielle_m2_phoenix_velina.combo.yml'
MIYABI_DESC = TEAMS_DIR / 'miyabi_burnice_soukaku.combo.yml'

WINDOW = (41, 99, Rect(100, 100, 1271, 689))
ASSIST_POINT = Point(1720, 709)
ASSIST = Battle.STATUS_QUICK_ASSIST_READY.value
CHAIN = Battle.STATUS_CHAIN_READY.value
DODGE_YELLOW = YoloStateEventEnum.DODGE_YELLOW.value
DODGE_RED = YoloStateEventEnum.DODGE_RED.value


@pytest.fixture
def replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Trace, Pipe]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    monkeypatch.setattr(btn_common, 'time', type('FastSleep', (), {'sleep': staticmethod(lambda _s: None)}))
    trace = Trace(monkeypatch)
    trace.battle.ctx.is_playcover_touch_ui = True
    monkeypatch.setattr(trace.controller, 'combat_prompt_viewport', lambda *_: WINDOW)
    pipe = Pipe(trace, monkeypatch)
    prepare_mouse(trace, monkeypatch, ASSIST_POINT, pipe.gate)
    monkeypatch.setattr(trace.controller, '_get_mac_virtual_hid_mouse', lambda: pipe.mouse)
    return trace, pipe


@pytest.fixture(params=[False, True], ids=['source', 'merged'])
def generated_remielle(
    replay: tuple[Trace, Pipe], request: pytest.FixtureRequest
) -> AutoBattleOperator:
    description = load_team_description(REMIELLE_DESC)
    preset = compile_team_description(description)
    name = 'Remielle M2 - Phoenix - Velina - Declarative'
    assert save_new(name, preset) == name
    assert load_draft(name, use_merged_file=request.param) == preset
    battle = replay[0].battle
    battle.last_check_in_battle = True
    operator = AutoBattleOperator(
        battle, 'auto_battle', name, read_from_merged=request.param
    )
    battle.auto_op = operator
    operator.init()
    request.addfinalizer(operator.dispose)
    return operator


def write_states(
    op: AutoBattleOperator,
    now: float,
    states: dict[str, int | None],
    ages: dict[str, float] | None = None,
) -> None:
    ages = ages or {}
    op.state_record_service.batch_update_states(
        [
            StateRecord(
                name,
                now - ages.get(name, 0),
                value if value is not None else 0,
                is_clear=value is None,
            )
            for name, value in states.items()
        ]
    )


def observe_assist(trace: Trace, *, age: float = 0, name: str = TEAM[1]) -> float:
    when = time.time() - age
    trace.battle._playcover_prompts.observe(
        PromptSample(
            when,
            trace.battle.state_record_service.started_at,
            ((PromptAction.ASSIST, PromptTarget(name, ASSIST_POINT)),),
            WINDOW,
        )
    )
    return when


def test_list_team_signals_exposes_resource_gauges_and_aliases() -> None:
    remielle_info = list_team_signals(['remielle', 'phoenix', 'velina'])
    assert [row['agent_name'] for row in remielle_info['team']] == TEAM
    remielle_states = [
        item['state_name'] for item in remielle_info['team'][0]['resource_states']
    ]
    assert remielle_states == ['蕾米埃尔-浮晖', '蕾米埃尔-虚曜']
    assert remielle_info['aliases']['remielle.ultimate_ready'] == '蕾米埃尔-终结技可用'
    assert remielle_info['aliases']['target.burn'] == '目标-异常-灼烧'

    miyabi_info = list_team_signals(['hoshimi_miyabi', 'burnice_white', 'soukaku'])
    gauges = [
        (row['resource_states'][0]['state_name'], row['resource_states'][0]['kind'], row['resource_states'][0]['nominal_detector_range'])
        for row in miyabi_info['team']
    ]
    assert gauges == [
        ('雅-落霜', 'count', '0..?'),
        ('柏妮思-燃点', 'length', '0..100'),
        ('苍角-涡流', 'count', '0..?'),
    ]


def test_all_agent_enum_state_metadata_distinguishes_length_count_and_exist() -> None:
    agents_with_states = [entry.value for entry in AgentEnum if entry.value.state_list]
    assert len(agents_with_states) == 38

    all_rows: list[dict[str, object]] = []
    for agent in agents_with_states:
        info = list_team_signals([agent.agent_id])
        rows = info['team'][0]['resource_states']
        all_rows.extend(rows)
        for row in rows:
            assert 'connect_cnt' not in row
            if row['kind'] == 'length':
                assert isinstance(row['max_length'], int)
                assert row['nominal_detector_range'] == f"0..{row['max_length']}"
            elif row['kind'] == 'count':
                assert row['max_length'] is None
                assert row['nominal_detector_range'] == '0..?'
            else:
                assert row['kind'] == 'exist'
                assert row['max_length'] is None
                assert row['nominal_detector_range'] == '0..1'
    assert len(all_rows) == 50

    trio = list_team_signals(['dialyn', 'yixuan', 'yidhari'])['team']
    assert [(s['state_name'], s['nominal_detector_range']) for s in trio[0]['resource_states']] == [
        ('琉音-客诉', '0..?'),
        ('琉音-好评', '0..120'),
    ]
    assert [(s['state_name'], s['nominal_detector_range']) for s in trio[1]['resource_states']] == [
        ('仪玄-玄墨值', '0..?'),
        ('仪玄-术法值全满', '0..1'),
        ('仪玄-术法值', '0..120'),
    ]
    assert [(s['state_name'], s['nominal_detector_range']) for s in trio[2]['resource_states']] == [
        ('伊德海莉-蓄力段数', '0..85'),
    ]


@pytest.mark.parametrize(
    ('mutator', 'pattern'),
    [
        (lambda d: d.update(schema_version=2), 'schema_version'),
        (lambda d: d.update(unknown_key=True), 'unknown_key'),
        (lambda d: d.update(team=['remielle', 'remielle']), r'team\[2\]'),
        (lambda d: d.update(team=['not_an_agent']), r'team\[1\]'),
        (
            lambda d: d['agents']['remielle']['moves'][0].update(
                when={'signal': '安比-不存在'}
            ),
            'not a detectable signal',
        ),
        (
            lambda d: d['agents']['remielle']['moves'][0].update(
                when={'signal': '蕾米埃尔-虚曜', 'min': 3, 'max': 1}
            ),
            'cannot exceed max',
        ),
        (
            lambda d: d['agents']['remielle']['moves'][0].update(
                per_visit=1, cooldown=5.0
            ),
            'either per_visit or cooldown',
        ),
        (
            lambda d: d['agents']['remielle']['moves'][1].update(per_visit=None),
            'verify_spend: requires per_visit: 1',
        ),
        (
            lambda d: d['dodge_policy'].update(mode='invalid_mode'),
            'dodge_policy.mode',
        ),
    ],
)
def test_invalid_team_descriptions_fail_with_actionable_locations(
    mutator: object, pattern: str
) -> None:
    raw = deepcopy(load_team_description(REMIELLE_DESC))
    assert callable(mutator)
    mutator(raw)
    with pytest.raises(ValueError, match=pattern):
        compile_team_description(raw)


def test_duplicate_keys_in_team_description_are_rejected(tmp_path: Path) -> None:
    bad = tmp_path / 'dup.combo.yml'
    bad.write_text('schema_version: 1\nschema_version: 1\n', encoding='utf-8')
    with pytest.raises(ValueError, match='distinct YAML keys'):
        load_team_description(bad)


def test_single_and_two_agent_teams_and_optional_opener_compile() -> None:
    solo = {
        'schema_version': 1,
        'team': ['hoshimi_miyabi'],
        'agents': {
            'hoshimi_miyabi': {
                'moves': [
                    {
                        'id': 'shimotsuki',
                        'name': 'Shimotsuki',
                        'button': 'basic',
                        'hold': 2.0,
                        'per_visit': 1,
                        'when': {'signal': '雅-落霜', 'equals': 6},
                    }
                ],
            }
        },
    }
    solo_preset = compile_team_description(solo)
    validate_preset(solo_preset)
    validate_touch_preset(solo_preset)
    assert len(solo_preset['scenes']) == 2  # Routine + Dodge; no Chain or Quick Assist for solo

    duo_with_opener = {
        'schema_version': 1,
        'team': ['hoshimi_miyabi', 'soukaku'],
        'opener': [
            {
                'name': 'Opener Soukaku EX into Next',
                'agent': 'soukaku',
                'button': 'special',
                'post_delay': 0.3,
                'handoff_next': 1,
            },
            {
                'name': 'Opener Miyabi entry slash',
                'agent': 'hoshimi_miyabi',
                'button': 'basic',
                'hold': 2.0,
            },
        ],
        'agents': {
            'hoshimi_miyabi': {
                'swap_in': {'signal': '雅-落霜', 'equals': 6},
                'moves': [
                    {
                        'id': 'shimotsuki',
                        'name': 'Shimotsuki',
                        'button': 'basic',
                        'hold': 2.0,
                        'per_visit': 1,
                        'when': {'signal': '雅-落霜', 'equals': 6},
                    }
                ],
            },
            'soukaku': {
                'swap_in': {'signal': 'soukaku.special_ready'},
                'moves': [
                    {
                        'id': 'ex',
                        'name': 'Soukaku EX',
                        'button': 'special',
                        'per_visit': 1,
                        'when': {'signal': 'soukaku.special_ready'},
                    }
                ],
            },
        },
    }
    duo_preset = compile_team_description(duo_with_opener)
    validate_preset(duo_preset)
    validate_touch_preset(duo_preset)
    opener_group = duo_preset['scenes'][0]['handlers'][0]
    assert opener_group['debug_name'] == 'Opener'
    assert OPENER_COMPLETED_FLAG in opener_group['states']


def test_remielle_declarative_marks_holds_and_orders_scene_priorities() -> None:
    generated = compile_team_description(load_team_description(REMIELLE_DESC))
    validate_preset(generated)
    validate_touch_preset(generated)

    set_marker = {'op_name': '设置状态', 'state': HOLD_IN_PROGRESS_FLAG}
    clear_marker = {'op_name': '清除状态', 'state': HOLD_IN_PROGRESS_FLAG}
    holds = 0
    for parent in generated['scenes'][0]['handlers']:
        for handler in parent['sub_handlers']:
            operations = handler.get('operations', [])
            for index, operation in enumerate(operations):
                if operation in (set_marker, clear_marker):
                    continue
                wrapped = (
                    index > 0
                    and operations[index - 1] == set_marker
                    and index + 1 < len(operations)
                    and operations[index + 1] == clear_marker
                )
                press = operation.get('press')
                if isinstance(press, (int, float)) and press >= 1.0:
                    holds += 1
                    assert wrapped, (parent['debug_name'], handler['debug_name'])
                else:
                    assert not wrapped, (parent['debug_name'], handler['debug_name'])
    assert holds >= 5

    scenes = generated['scenes']
    dodge = next(scene for scene in scenes if DODGE_YELLOW in scene['triggers'])
    assist = next(scene for scene in scenes if ASSIST in scene['triggers'])
    chain = next(scene for scene in scenes if CHAIN in scene['triggers'])
    assert (
        scenes[0]['priority'],
        dodge['priority'],
        assist['priority'],
        chain['priority'],
    ) == (10, 50, 80, 100)


def test_remielle_parity_velina_ex_ultimate_and_fan_release(
    replay: tuple[Trace, Pipe],
    generated_remielle: AutoBattleOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service

    # 1. First EX matches on Windbloom 0 + Special ready, then blocks duplicate spam while Windbloom stays 0.
    captured_at = frame(trace, 2)
    write_states(generated_remielle, captured_at, {'维琳娜-风华': 0, '维琳娜-特殊技可用': 1})
    assert match(generated_remielle, 'Build first Windbloom stage').run_async().result(timeout=3)
    assert pipe.writes == ['click 1 100']
    captured_at = frame(trace, 2)
    write_states(generated_remielle, captured_at, {'维琳娜-风华': 0, '维琳娜-特殊技可用': 1})
    assert generated_remielle.normal_scene.match_execution(time.time()) is None

    # 2. Second EX matches once Windbloom advances to 46.
    write_states(generated_remielle, captured_at, {'维琳娜-风华': 46, '维琳娜-特殊技可用': 1})
    assert match(generated_remielle, 'Build second Windbloom stage').run_async().result(timeout=3)

    # 3. Ultimate takes priority at Windbloom 95, throttles for 8 s, and waits during recent fan return.
    now = frame(trace, 2)
    write_states(generated_remielle, now, {'维琳娜-风华': 95, '维琳娜-终结技可用': 1})
    info = generated_remielle.normal_scene.match_execution(now)
    assert info is not None and 'Velina Ultimate when ready' in info.expr_display

    write_states(
        generated_remielle,
        now,
        {'维琳娜-终结技可用': 1, '自定义-Velina ultimate cooldown': 1},
        {'自定义-Velina ultimate cooldown': 2.0},
    )
    info = generated_remielle.normal_scene.match_execution(now)
    assert info is not None and 'Eye of the Storm' in info.expr_display

    write_states(
        generated_remielle,
        now,
        {'维琳娜-终结技可用': 1, '自定义-Velina fan input returned': 1},
        {'自定义-Velina fan input returned': 1.0},
    )
    info = generated_remielle.normal_scene.match_execution(now)
    assert info is None or 'Velina Ultimate when ready' not in info.expr_display

    # 4. Eye of the Storm records input-returned after press release and before 0.8 s settle.
    pipe.writes.clear()
    now = frame(trace, 2)
    write_states(
        generated_remielle,
        now,
        {'维琳娜-风华': 90, '维琳娜-终结技可用': None, '自定义-Velina fan input returned': None},
    )
    returned = service.get_state_recorder('自定义-Velina fan input returned')
    settled: list[float] = []

    def mark_settle(wait_op: AtomicWait) -> None:
        assert pipe.writes == ['press 1 0', 'release 1 0']
        assert returned.last_record_time > 0
        settled.append(wait_op.wait_seconds)

    monkeypatch.setattr(AtomicWait, 'execute', mark_settle)
    assert match(generated_remielle, 'Eye of the Storm').run_async().result(timeout=5)
    assert settled == [0.8]


@pytest.mark.parametrize('assist', [False, True], ids=['post-fan-next', 'entry-assist'])
def test_remielle_parity_fresh_entry_stock_matrix(
    replay: tuple[Trace, Pipe],
    generated_remielle: AutoBattleOperator,
    assist: bool,
) -> None:
    trace, _pipe = replay
    service = trace.battle.state_record_service
    if assist:
        capture = frame(trace, 2)
        service.batch_update_states(
            [
                StateRecord('维琳娜-风华', capture, 0),
                StateRecord('蕾米埃尔-虚曜', capture, 3),
                StateRecord('蕾米埃尔-浮晖', capture, 50),
            ]
        )
        trace.observe(ASSIST)
        trace.observe(f'快速支援-{TEAM[0]}')
        premature, _ = generated_remielle._match_scene(
            generated_remielle.trigger_2_scene[ASSIST], time.time()
        )
        assert premature is None
        trace.observe('自定义-Phoenix revisited')
    else:
        past = time.time() - 4.0
        service.batch_update_states(
            [
                StateRecord('自定义-Velina fan ever attempted', past),
                StateRecord('自定义-Velina fan input returned', past),
            ]
        )
    samples = [
        (3, 1, 0, True),
        (3, 50, 0, True),
        (3, 74, 0, True),
        (3, 0, 0, True),
        (1, 0, 0, True),
        (3, 75, 0, False),
        (0, 0, 0, False),
        (2, 50, 0, False),
        (None, 50, 0, False),
        (3, None, 0, False),
        (3, 50, 0.5, False),
        (3, 0, 0.5, False),
    ]
    scene = (
        generated_remielle.trigger_2_scene[ASSIST]
        if assist
        else generated_remielle.normal_scene
    )
    expected_rule = (
        'Accept a stocked Remielle entry assist'
        if assist
        else 'Recover via eligible Remielle'
    )
    for stock, radiance, age, allowed in samples:
        capture = frame(trace, 2)
        service.batch_update_states(
            [
                StateRecord('维琳娜-风华', capture, 0),
                StateRecord('维琳娜-特殊技可用', capture, is_clear=True),
                StateRecord('蕾米埃尔-虚曜', capture - age, stock, is_clear=stock is None),
                StateRecord(
                    '蕾米埃尔-浮晖', capture - age, radiance, is_clear=radiance is None
                ),
            ]
        )
        if assist:
            trace.observe(ASSIST)
            trace.observe(f'快速支援-{TEAM[0]}')
        matched, _ = generated_remielle._match_scene(scene, time.time())
        if allowed:
            assert matched is not None and expected_rule in matched.expr_display, (
                stock,
                radiance,
                age,
            )
        else:
            assert matched is None or expected_rule not in matched.expr_display, (
                stock,
                radiance,
                age,
            )


def test_remielle_parity_missed_assist_recovery_and_rebuild(
    replay: tuple[Trace, Pipe],
    generated_remielle: AutoBattleOperator,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    service = battle.state_record_service

    # Reverse Quick Assist to Phoenix in slot 3 (后台-2) after Eye of the Storm.
    now = frame(trace, 2)
    write_states(
        generated_remielle,
        now,
        {
            '自定义-Velina fan ever attempted': 1,
            '自定义-Velina fan attempted': 1,
            '自定义-Velina fan input returned': 1,
            '维琳娜-风华': 0,
            ASSIST: 1,
            f'快速支援-{TEAM[1]}': 1,
        },
    )
    observe_assist(trace)
    assert match(generated_remielle, 'Return to Phoenix', ASSIST).run_async().result(timeout=3)
    assert battle.playcover_prompt_pending(time.time())
    time.sleep(PROMPT_CONFIRM_SECONDS + 0.05)
    battle.confirm_playcover_prompt(TEAM[2], frame(trace, 2))

    # When no reverse assist succeeded and Remielle lacks entry stock, Velina rearms and builds energy.
    captured_at = frame(trace, 2)
    service.batch_update_states(
        [
            StateRecord('维琳娜-风华', captured_at, 0),
            StateRecord('蕾米埃尔-虚曜', captured_at, 0),
            StateRecord('蕾米埃尔-浮晖', captured_at, 56),
            StateRecord('维琳娜-特殊技可用', captured_at, is_clear=True),
            StateRecord('自定义-Velina fan input returned', captured_at - 4.0),
            StateRecord('自定义-Velina ex_first attempted', captured_at - 4.0),
            StateRecord('自定义-Velina ex_second attempted', captured_at - 4.0),
        ]
    )
    pipe.writes.clear()
    assert match(generated_remielle, 'Rearm Velina after a missed reverse assist').run_async().result(timeout=3)
    assert match(generated_remielle, 'Build Velina energy').run_async().result(timeout=3)
    captured_at = frame(trace, 2)
    write_states(generated_remielle, captured_at, {'维琳娜-风华': 0, '维琳娜-特殊技可用': 1})
    assert match(generated_remielle, 'Build first Windbloom stage').run_async().result(timeout=3)


def test_remielle_parity_spend_recovery_shift_chain_and_phoenix_stages(
    replay: tuple[Trace, Pipe],
    generated_remielle: AutoBattleOperator,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service

    # 1. Spend stall recovery: clears attempt flag after 4 s if Voidflare remains (< 5 s total).
    start = frame(trace, 0)
    write_states(
        generated_remielle,
        start,
        {'蕾米埃尔-虚曜': 3, '蕾米埃尔-浮晖': 0, '自定义-Remielle spend attempted': 1},
        {'自定义-Remielle spend attempted': 2.0},
    )
    early = generated_remielle.normal_scene.match_execution(start)
    assert early is None or 'Retry a spend that left Voidflare' not in early.expr_display

    retry_at = start + 2.2
    write_states(
        generated_remielle,
        retry_at,
        {
            '前台-蕾米埃尔': 1,
            '后台-1-菲欧妮': 1,
            '后台-2-维琳娜': 1,
            '蕾米埃尔-虚曜': 3,
            '蕾米埃尔-浮晖': 0,
        },
    )
    info = generated_remielle.normal_scene.match_execution(retry_at)
    assert info is not None and 'Retry a spend that left Voidflare' in info.expr_display
    service.update_state(StateRecord('自定义-Remielle spend attempted', is_clear=True))
    info = generated_remielle.normal_scene.match_execution(retry_at)
    assert info is not None and 'Spend observed Voidflare' in info.expr_display

    # 2. Two-sample Shift confirmation -> Interrupted Shift retry -> Request Phoenix -> Assist -> Stalled retry.
    now = frame(trace, 0)
    write_states(generated_remielle, now, {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 97})
    assert match(generated_remielle, 'Check Shift after refill').run_async().result(timeout=3)
    now = frame(trace, 0)
    write_states(generated_remielle, now, {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 97})
    started = Event()
    pipe.on_ack = started.set
    shift_exec = match(generated_remielle, 'Shift after refill')
    fut = shift_exec.run_async()
    try:
        assert started.wait(2)
    finally:
        shift_exec.stop()
    assert not fut.result(timeout=3)
    assert service.get_state_recorder('自定义-Remielle shift input returned').last_record_time <= 0

    pipe.on_ack = None
    service.update_state(
        StateRecord('自定义-Remielle shift attempted', trigger_time_add=2.1)
    )
    now = frame(trace, 0)
    write_states(generated_remielle, now, {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 97})
    assert match(generated_remielle, 'Retry one interrupted Shift after refill').run_async().result(timeout=5)
    now = frame(trace, 0)
    write_states(generated_remielle, now, {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 97})
    assert match(generated_remielle, 'Request Phoenix').run_async().result(timeout=3)

    # Quick Assist to Phoenix after Shift (< 1 s).
    checked_at = frame(trace, 0)
    write_states(
        generated_remielle,
        checked_at,
        {
            ASSIST: 1,
            '快速支援-菲欧妮': 1,
            '自定义-Remielle shift attempted': 1,
            '自定义-Remielle shift input returned': 1,
        },
        {
            '自定义-Remielle shift attempted': 2.2,
            '自定义-Remielle shift input returned': 0.2,
        },
    )
    qa_info = generated_remielle.trigger_2_scene[ASSIST].match_execution(checked_at)
    assert qa_info is not None and 'Accept Phoenix assist after Shift' in qa_info.expr_display

    # Stalled Shift re-requests Phoenix after 8 s, but not when Phoenix was requested 1 s ago.
    now = frame(trace, 0)
    write_states(
        generated_remielle,
        now,
        {
            ASSIST: None,
            '快速支援-菲欧妮': None,
            '蕾米埃尔-虚曜': 0,
            '蕾米埃尔-浮晖': 97,
            '自定义-Remielle shift attempted': 1,
            '自定义-Remielle shift input returned': 1,
            '自定义-Phoenix requested': 1,
        },
        {
            '自定义-Remielle shift attempted': 9.0,
            '自定义-Remielle shift input returned': 7.0,
            '自定义-Phoenix requested': 1.0,
        },
    )
    suppressed = generated_remielle.normal_scene.match_execution(now)
    assert suppressed is None or 'Request Phoenix again' not in suppressed.expr_display

    write_states(
        generated_remielle,
        now,
        {'自定义-Phoenix requested': None},
    )
    stalled = generated_remielle.normal_scene.match_execution(now)
    assert stalled is not None and 'Request Phoenix again after a stalled Shift' in stalled.expr_display

    # Missed-Chain PlayCover handoff recovery matches when PlayCover-连携后待切人 is fresh after Shift.
    write_states(
        generated_remielle,
        now,
        {
            Battle.PLAYCOVER_MISSED_CHAIN_HUD.value: 1,
            '自定义-Remielle shift attempted': 1,
            '自定义-Remielle shift input returned': 1,
            '自定义-Phoenix requested': None,
        },
        {
            '自定义-Remielle shift attempted': 4.3,
            '自定义-Remielle shift input returned': 2.1,
        },
    )
    missed_chain = generated_remielle.normal_scene.match_execution(now)
    assert missed_chain is not None and 'Recover one Phoenix handoff after missed Chain' in missed_chain.expr_display
    write_states(
        generated_remielle,
        now,
        {Battle.PLAYCOVER_MISSED_CHAIN_HUD.value: None},
    )

    # 3. Phoenix staged EX: 1st -> waits < 1 s -> 2nd at 1.5 s -> Basic fallback after 2nd.
    now = frame(trace, 1)
    write_states(generated_remielle, now, {'菲欧妮-燔焰': 0})
    assert match(generated_remielle, 'Observe Phoenix').run_async().result(timeout=3)
    now = frame(trace, 1)
    write_states(
        generated_remielle,
        now,
        {'菲欧妮-燔焰': 0, '维琳娜-风华': 0, '菲欧妮-特殊技可用': 1},
    )
    assert match(generated_remielle, 'Try one ready Special').run_async().result(timeout=3)

    now = frame(trace, 1)
    write_states(
        generated_remielle,
        now,
        {
            '菲欧妮-燔焰': 0,
            '维琳娜-风华': 0,
            '菲欧妮-特殊技可用': 1,
            '自定义-Phoenix ex 1 attempted': 1,
        },
        {'自定义-Phoenix ex 1 attempted': 0.3},
    )
    wait_info = generated_remielle.normal_scene.match_execution(now)
    assert wait_info is not None and 'Build Pyre with Basic' in wait_info.expr_display

    write_states(
        generated_remielle,
        now,
        {'自定义-Phoenix ex 1 attempted': 1},
        {'自定义-Phoenix ex 1 attempted': 1.5},
    )
    assert match(generated_remielle, 'Try a second ready Special').run_async().result(timeout=3)
    after_second = generated_remielle.normal_scene.match_execution(time.time())
    assert after_second is not None and 'Build Pyre with Basic' in after_second.expr_display


def test_remielle_parity_chain_and_dodge_hold_protection(
    replay: tuple[Trace, Pipe],
    generated_remielle: AutoBattleOperator,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service

    # Chain priority: Phoenix prefers stocked Remielle on right, else Velina.
    now = frame(trace, 1)
    write_states(
        generated_remielle,
        now,
        {
            CHAIN: 1,
            '连携技-1-维琳娜': 1,
            '连携技-2-蕾米埃尔': 1,
            '蕾米埃尔-虚曜': 2,
        },
    )
    chain_info = generated_remielle.trigger_2_scene[CHAIN].match_execution(now)
    assert chain_info is not None and 'Chain from 菲欧妮 to 蕾米埃尔 on right' in chain_info.expr_display
    write_states(generated_remielle, now, {CHAIN: None})

    # Dodge waits while Hold in progress is fresh (1 s), fires once stale (3.5 s), and ignores stale flashes (0.5 s).
    dodge_scene = generated_remielle.trigger_2_scene[DODGE_YELLOW]
    now = time.time()
    write_states(
        generated_remielle,
        now,
        {DODGE_YELLOW: 1, HOLD_IN_PROGRESS_FLAG: 1},
        {DODGE_YELLOW: 0.1, HOLD_IN_PROGRESS_FLAG: 1.0},
    )
    assert dodge_scene.match_execution(now) is None

    write_states(
        generated_remielle,
        now,
        {DODGE_RED: 1, HOLD_IN_PROGRESS_FLAG: 1},
        {DODGE_RED: 0.1, HOLD_IN_PROGRESS_FLAG: 3.5},
    )
    assert dodge_scene.match_execution(now) is not None

    write_states(
        generated_remielle,
        now,
        {DODGE_YELLOW: 1, DODGE_RED: None},
        {DODGE_YELLOW: 0.5},
    )
    assert dodge_scene.match_execution(now) is None

    # Live hold execution blocks concurrent yellow flash until release, then dodges cleanly.
    pipe.writes.clear()
    captured_at = frame(trace, 0)
    write_states(
        generated_remielle,
        captured_at,
        {
            '蕾米埃尔-虚曜': 0,
            '蕾米埃尔-浮晖': 97,
            '自定义-Remielle shift check': 1,
            '自定义-Remielle shift attempted': None,
            '自定义-Remielle shift input returned': None,
            '自定义-Phoenix requested': None,
        },
        {'自定义-Remielle shift check': 0.6},
    )
    info = generated_remielle.normal_scene.match_execution(time.time())
    assert info is not None and 'Shift after refill' in info.expr_display
    info.priority = generated_remielle.normal_scene.priority
    generated_remielle.is_running = True
    with generated_remielle._task_lock:
        hold_future = generated_remielle._start_task(
            info, id(generated_remielle.normal_scene), time.time()
        )
    hold_future.add_done_callback(generated_remielle._on_task_done)
    try:
        deadline = time.monotonic() + 1.0
        while not pipe.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert pipe.writes == ['press 1 0']
        service._update_state_recorder(StateRecord(DODGE_YELLOW, time.time()))
        generated_remielle._trigger_scene(DODGE_YELLOW)
        assert pipe.writes == ['press 1 0']
        assert hold_future.result(timeout=4)
        assert pipe.writes == ['press 1 0', 'release 1 0']
        service._update_state_recorder(StateRecord(DODGE_YELLOW, time.time()))
        generated_remielle._trigger_scene(DODGE_YELLOW)
        deadline = time.monotonic() + 2.0
        while 'click 1 100' not in pipe.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert pipe.writes == ['press 1 0', 'release 1 0', 'click 1 100']
    finally:
        generated_remielle.stop_running()


def test_second_team_miyabi_burnice_soukaku_validates_and_routes(
    replay: tuple[Trace, Pipe],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Confirm every agent on the second team has AgentEnum per-agent resource state definitions.
    team_enums = (AgentEnum.HOSHIMI_MIYABI, AgentEnum.BURNICE_WHITE, AgentEnum.SOUKAKU)
    for entry in team_enums:
        assert entry.value.state_list, entry.value.agent_id

    # Verify PlayCover prompt templates exist for all three agents.
    loader = TemplateLoader()
    with monkeypatch.context() as patch:
        patch.setattr(os_utils, 'get_work_dir', lambda: str(ROOT))
        for entry in team_enums:
            for key in entry.value.template_id_list:
                for prefix in ('avatar_chain_', 'avatar_quick_'):
                    assert loader.get_template('battle', prefix + key) is not None

    description = load_team_description(MIYABI_DESC)
    preset = compile_team_description(description)
    validate_preset(preset)
    validate_touch_preset(preset)

    name = 'Miyabi - Burnice - Soukaku Disorder'
    assert save_new(name, preset) == name
    trace, _pipe = replay
    disorder_team = ['雅', '柏妮思', '苍角']
    trace.battle.agent_context.team_info = TeamInfo(disorder_team)
    op = AutoBattleOperator(trace.battle, 'auto_battle', name)
    trace.battle.auto_op = op
    op.init()
    try:
        now = time.time()
        # 1. Miyabi on field with 6 Fallen Frost -> Shimotsuki 2.0 s charged Basic hold.
        write_states(
            op,
            now,
            {
                '前台-雅': 1,
                '后台-1-柏妮思': 1,
                '后台-2-苍角': 1,
                '雅-落霜': 6,
                '雅-终结技可用': 1,
            },
        )
        m1 = op.normal_scene.match_execution(now)
        assert m1 is not None and 'Shimotsuki 6-Frost charged slash' in m1.expr_display

        # 2. Once Frost is spent (2 pips) and Miyabi has no EX/Ultimate, swaps to ready Burnice via Next.
        write_states(
            op,
            now,
            {
                '雅-落霜': 2,
                '雅-终结技可用': None,
                '雅-特殊技可用': None,
                '柏妮思-特殊技可用': 1,
            },
        )
        m2 = op.normal_scene.match_execution(now)
        assert m2 is not None and 'Request Burnice' in m2.expr_display

        # 3. Burnice on field with low Heat and Special ready -> Hold Special double flamethrower.
        write_states(
            op,
            now,
            {
                '前台-雅': None,
                '前台-柏妮思': 1,
                '后台-1-苍角': 1,
                '后台-2-雅': 1,
                '柏妮思-燃点': 40,
                '柏妮思-特殊技可用': 1,
                '自定义-Burnice requested': None,
            },
        )
        m3 = op.normal_scene.match_execution(now)
        assert m3 is not None and 'Hold Special double flamethrower' in m3.expr_display

        # 4. Soukaku on field at 3 Vortex -> Fly the Flag 1.5 s Special hold.
        write_states(
            op,
            now,
            {
                '前台-柏妮思': None,
                '前台-苍角': 1,
                '后台-1-雅': 1,
                '后台-2-柏妮思': 1,
                '苍角-涡流': 3,
            },
        )
        m4 = op.normal_scene.match_execution(now)
        assert m4 is not None and 'Fly the Flag at 3 Vortex' in m4.expr_display

        # 5. Yellow-flash parry swaps to ready 后台-1 teammate; red flash dodges instead.
        dodge_scene = op.trigger_2_scene[DODGE_YELLOW]
        write_states(
            op,
            now,
            {
                '前台-雅': 1,
                '前台-苍角': None,
                '后台-1-柏妮思': 1,
                '后台-2-苍角': 1,
                '柏妮思-特殊技可用': 1,
                DODGE_YELLOW: 1,
            },
            {DODGE_YELLOW: 0.1},
        )
        parry = dodge_scene.match_execution(now)
        assert parry is not None and 'Parry yellow flash into Burnice' in parry.expr_display

        write_states(
            op,
            now,
            {DODGE_YELLOW: None, DODGE_RED: 1},
            {DODGE_RED: 0.1},
        )
        red_dodge = dodge_scene.match_execution(now)
        assert red_dodge is not None and 'Dodge attack flash outside holds' in red_dodge.expr_display
    finally:
        op.dispose()


def _physical_ops(operations: list[dict[str, object]]) -> list[tuple[object, ...]]:
    return [
        (
            op.get('op_name'),
            op.get('press'),
            op.get('seconds'),
            op.get('post_delay'),
            op.get('prompt_agent'),
            op.get('after_chain_target'),
        )
        for op in operations
        if 'state' not in op and 'state_list' not in op
    ]


def _load_verified_guide_bytes() -> bytes | None:
    candidates = (
        ROOT / 'config' / 'auto_battle' / f'{GUIDE_NAME}.yml',
        Path(
            '/Users/thangbui/.orca/bots/ceo/plans/261212-12-combo-editor/guide-revised'
        )
        / f'{GUIDE_NAME}.yml',
    )
    for candidate in candidates:
        if candidate.is_file() and not candidate.is_symlink():
            raw = candidate.read_bytes()
            if hashlib.sha256(raw).hexdigest() == GUIDE_SHA256:
                return raw
    return None


def test_remielle_declarative_prevents_flicker_and_premature_fresh_swaps() -> None:
    preset = compile_team_description(load_team_description(REMIELLE_DESC))

    # 1. Flicker profiles: (0,95)->(1,95) waits 0.55 s then holds Basic 2.0 s; (0,95)->(0,95) shifts on sample 2.
    flicker_expected = [
        ([(0, 95), (1, 95)], [['等待秒数0.55'], ['按键-普通攻击2.0']]),
        ([(0, 95), (0, 95)], [['等待秒数0.55'], ['按键-特殊攻击2.0']]),
        ([(1, 0), (1, 0)], [['按键-普通攻击2.0'], ['按键-普通攻击']]),
    ]
    for profile, expected in flicker_expected:
        preview = Preview(preset)
        observed: list[list[str]] = []
        for stock, radiance in profile:
            snap = {
                '前台-蕾米埃尔': (0.01, 1),
                '后台-1-菲欧妮': (0.01, 1),
                '后台-2-维琳娜': (0.01, 1),
                '蕾米埃尔-虚曜': (0.01, stock),
                '蕾米埃尔-浮晖': (0.01, radiance),
            }
            step = preview.step(snap, None)
            observed.append(
                [
                    f"{op['op_name']}{op.get('press', op.get('seconds', ''))}"
                    for op in step.operations
                    if 'state' not in op
                ]
            )
        assert observed == expected, profile

    # 2. Fresh Velina with Voidflare 1 / Radiance 0 / Windbloom 0 and no prior flags sends nothing.
    velina_preview = Preview(preset)
    for _ in range(3):
        res = velina_preview.step(
            {
                '前台-维琳娜': (0.01, 1),
                '后台-1-蕾米埃尔': (0.01, 1),
                '后台-2-菲欧妮': (0.01, 1),
                '蕾米埃尔-虚曜': (0.01, 1),
                '蕾米埃尔-浮晖': (0.01, 0),
                '维琳娜-风华': (0.01, 0),
            },
            None,
        )
        assert _physical_ops(res.operations) == []
        velina_preview.clock += 0.6

    # 3. Fresh Phoenix with depleted Remielle reserve and no prior fan settles then builds Pyre with Basic.
    phoenix_preview = Preview(preset)
    phoenix_steps: list[list[tuple[object, ...]]] = []
    for _ in range(3):
        res = phoenix_preview.step(
            {
                '前台-菲欧妮': (0.01, 1),
                '后台-1-维琳娜': (0.01, 1),
                '后台-2-蕾米埃尔': (0.01, 1),
                '蕾米埃尔-虚曜': (0.01, 1),
                '蕾米埃尔-浮晖': (0.01, 0),
                '菲欧妮-燔焰': (0.01, 20),
                '维琳娜-风华': (0.01, 0),
            },
            None,
        )
        phoenix_steps.append(_physical_ops(res.operations))
        phoenix_preview.clock += 0.6
    assert phoenix_steps == [
        [('等待秒数', None, 0.5, None, None, None)],
        [('按键-普通攻击', None, None, 0.5, None, None)],
        [('按键-普通攻击', None, None, 0.5, None, None)],
    ]


def test_side_by_side_behavioral_parity_against_pinned_guide(
    replay: tuple[Trace, Pipe],
) -> None:
    guide_bytes = _load_verified_guide_bytes()
    if guide_bytes is None:
        pytest.skip('SHA-pinned Remielle Guide YAML is not present on this machine.')

    old_preset = derive_automatic_rotation(yaml.safe_load(guide_bytes))
    new_preset = compile_team_description(load_team_description(REMIELLE_DESC))
    validate_preset(old_preset)
    validate_touch_preset(old_preset)
    validate_preset(new_preset)
    validate_touch_preset(new_preset)

    # 1. Exact side-by-side equivalence on flicker profiles.
    for profile in ([(0, 95), (1, 95)], [(0, 95), (0, 95)], [(1, 0), (1, 0)]):
        p_old, p_new = Preview(old_preset), Preview(new_preset)
        for stock, radiance in profile:
            snap = {
                '前台-蕾米埃尔': (0.01, 1),
                '后台-1-菲欧妮': (0.01, 1),
                '后台-2-维琳娜': (0.01, 1),
                '蕾米埃尔-虚曜': (0.01, stock),
                '蕾米埃尔-浮晖': (0.01, radiance),
            }
            assert _physical_ops(p_new.step(snap, None).operations) == _physical_ops(
                p_old.step(snap, None).operations
            )

    # 2. Exact side-by-side equivalence on all 4 multi-tick compare profiles.
    compare_cases = [
        (
            'Remielle 0/95',
            {
                '前台-蕾米埃尔': 1,
                '后台-1-菲欧妮': 1,
                '后台-2-维琳娜': 1,
                '蕾米埃尔-虚曜': 0,
                '蕾米埃尔-浮晖': 95,
            },
        ),
        (
            'Remielle 1/0',
            {
                '前台-蕾米埃尔': 1,
                '后台-1-菲欧妮': 1,
                '后台-2-维琳娜': 1,
                '蕾米埃尔-虚曜': 1,
                '蕾米埃尔-浮晖': 0,
            },
        ),
        (
            'Phoenix reserve depleted',
            {
                '前台-菲欧妮': 1,
                '后台-1-维琳娜': 1,
                '后台-2-蕾米埃尔': 1,
                '蕾米埃尔-虚曜': 1,
                '蕾米埃尔-浮晖': 0,
                '菲欧妮-燔焰': 20,
                '维琳娜-风华': 0,
            },
        ),
        (
            'Velina with stock',
            {
                '前台-维琳娜': 1,
                '后台-1-蕾米埃尔': 1,
                '后台-2-菲欧妮': 1,
                '蕾米埃尔-虚曜': 1,
                '蕾米埃尔-浮晖': 0,
                '维琳娜-风华': 0,
            },
        ),
    ]
    for desc, raw_states in compare_cases:
        p_old, p_new = Preview(old_preset), Preview(new_preset)
        for tick in range(3):
            snap = {k: (0.01, v) for k, v in raw_states.items()}
            old_ops = _physical_ops(p_old.step(snap, None).operations)
            new_ops = _physical_ops(p_new.step(snap, None).operations)
            assert new_ops == old_ops, (desc, tick, old_ops, new_ops)
            p_old.clock += 0.6
            p_new.clock += 0.6

    # 3. Full end-to-end rotation trace: opener -> Shift -> Phoenix -> Velina fan -> reverse Assist ->
    #    post-fan return confirm -> Reserve depletion -> Entry depletion -> Velina Ultimate priority ->
    #    Remielle re-entry Ultimate priority -> Contradicted Shift reconsideration & second pause.
    rem_front = {'前台-蕾米埃尔': 1, '后台-1-菲欧妮': 1, '后台-2-维琳娜': 1}
    phx_front = {'前台-菲欧妮': 1, '后台-1-维琳娜': 1, '后台-2-蕾米埃尔': 1}
    vel_front = {'前台-维琳娜': 1, '后台-1-蕾米埃尔': 1, '后台-2-菲欧妮': 1}

    full_sequence: list[tuple[str, dict[str, int], list[str] | None, float]] = [
        ('opener spend', {**rem_front, '蕾米埃尔-虚曜': 3, '蕾米埃尔-浮晖': 100}, None, 0.0),
        ('check empty pips', {**rem_front, '蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 96}, None, 0.0),
        ('shift after refill', {**rem_front, '蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 96}, None, 0.0),
        ('contradict shift 1st', {**rem_front, '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 96}, None, 0.0),
        ('spend reconsidered pip', {**rem_front, '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 96}, None, 0.0),
        ('check empty again', {**rem_front, '蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 96}, None, 0.0),
        ('shift again', {**rem_front, '蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 96}, None, 0.0),
        ('request phoenix', {**rem_front, '蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 96}, None, 0.0),
        ('observe phoenix', {**phx_front, '菲欧妮-燔焰': 100, '维琳娜-风华': 0}, None, 0.0),
        ('phoenix ultimate', {**phx_front, '菲欧妮-燔焰': 100, '菲欧妮-终结技可用': 1}, None, 0.2),
        ('phoenix delayed basic', {**phx_front, '菲欧妮-燔焰': 100}, None, 0.0),
        ('purifying flame', {**phx_front, '菲欧妮-燔焰': 100, '目标-异常-灼烧': 1}, None, 0.0),
        ('ascension', {**phx_front, '菲欧妮-燔焰': 40, '菲欧妮-升变': 1, '菲欧妮-特殊技可用': 1}, None, 0.0),
        ('ex 1', {**phx_front, '菲欧妮-燔焰': 40, '菲欧妮-特殊技可用': 1}, None, 0.3),
        ('ex 2', {**phx_front, '菲欧妮-燔焰': 40, '菲欧妮-特殊技可用': 1}, None, 0.0),
        ('setup velina', {**phx_front, '菲欧妮-燔焰': 40, '维琳娜-风华': 0, '维琳娜-特殊技可用': 1}, None, 0.0),
        ('observe velina', {**vel_front, '维琳娜-风华': 0, '维琳娜-特殊技可用': 1}, None, 0.0),
        ('velina ex 1', {**vel_front, '维琳娜-风华': 0, '维琳娜-特殊技可用': 1}, None, 0.0),
        ('velina ex 2', {**vel_front, '维琳娜-风华': 50, '维琳娜-特殊技可用': 1}, None, 0.0),
        ('eye of the storm', {**vel_front, '维琳娜-风华': 95}, None, 0.0),
        (
            'reverse assist to phoenix',
            {**vel_front, '维琳娜-风华': 0, ASSIST: 1, '快速支援-菲欧妮': 1},
            [ASSIST],
            0.0,
        ),
        ('check return drop', {**phx_front, '菲欧妮-燔焰': 30, '维琳娜-风华': 0}, None, 0.0),
        ('confirm return drop', {**phx_front, '菲欧妮-燔焰': 30, '维琳娜-风华': 0}, None, 0.0),
        (
            'check reserve depletion',
            {**phx_front, '菲欧妮-燔焰': 30, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0},
            None,
            0.0,
        ),
        (
            'request velina after depletion',
            {**phx_front, '菲欧妮-燔焰': 30, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0},
            None,
            0.0,
        ),
        (
            'observe velina return',
            {**vel_front, '维琳娜-风华': 0, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0},
            None,
            0.0,
        ),
        (
            'velina ultimate above depletion',
            {**vel_front, '维琳娜-风华': 0, '维琳娜-终结技可用': 1, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0},
            None,
            0.0,
        ),
        (
            'check entry depletion',
            {**vel_front, '维琳娜-风华': 0, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0},
            None,
            0.0,
        ),
        (
            'request remielle after depletion',
            {**vel_front, '维琳娜-风华': 0, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0},
            None,
            0.0,
        ),
        ('settle remielle entry', {**rem_front, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0}, None, 0.0),
        (
            'remielle ultimate before spend',
            {**rem_front, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0, '蕾米埃尔-终结技可用': 1},
            None,
            0.0,
        ),
        ('remielle spend after ultimate', {**rem_front, '蕾米埃尔-虚曜': 2, '蕾米埃尔-浮晖': 0}, None, 0.0),
    ]

    p_old, p_new = Preview(old_preset), Preview(new_preset)
    for label_step, raw_states, event, extra_dt in full_sequence:
        snap = {k: (0.01, v) for k, v in raw_states.items()}
        r_old = p_old.step(snap, event)
        r_new = p_new.step(snap, event)
        assert _physical_ops(r_new.operations) == _physical_ops(r_old.operations), (
            label_step,
            r_old.handler,
            r_new.handler,
            _physical_ops(r_old.operations),
            _physical_ops(r_new.operations),
        )
        assert _physical_ops(r_new.operations), f'{label_step}: expected an operation'
        if extra_dt:
            p_old.clock += extra_dt
            p_new.clock += extra_dt

    # 4. Side-by-side check on real AutoBattleOperator harness: Velina Ultimate priority over post-fan recovery.
    trace, _pipe = replay
    assert save_new('Pinned Guide Derived', old_preset) == 'Pinned Guide Derived'
    old_op = AutoBattleOperator(trace.battle, 'auto_battle', 'Pinned Guide Derived')
    assert save_new('Declarative Remielle', new_preset) == 'Declarative Remielle'
    new_op = AutoBattleOperator(trace.battle, 'auto_battle', 'Declarative Remielle')
    old_op.init()
    new_op.init()
    try:
        captured_at = frame(trace, 2)
        past = captured_at - 4.0
        old_op.state_record_service.batch_update_states(
            [
                StateRecord('前台-维琳娜', captured_at, 1),
                StateRecord('后台-1-蕾米埃尔', captured_at, 1),
                StateRecord('后台-2-菲欧妮', captured_at, 1),
                StateRecord('维琳娜-风华', captured_at, 0),
                StateRecord('维琳娜-终结技可用', captured_at, 1),
                StateRecord('蕾米埃尔-虚曜', captured_at, 3),
                StateRecord('蕾米埃尔-浮晖', captured_at, 50),
                StateRecord('自定义-First fan attempted', past, 1),
                StateRecord('自定义-Fan input returned', past, 1),
            ]
        )
        new_op.state_record_service.batch_update_states(
            [
                StateRecord('前台-维琳娜', captured_at, 1),
                StateRecord('后台-1-蕾米埃尔', captured_at, 1),
                StateRecord('后台-2-菲欧妮', captured_at, 1),
                StateRecord('维琳娜-风华', captured_at, 0),
                StateRecord('维琳娜-终结技可用', captured_at, 1),
                StateRecord('蕾米埃尔-虚曜', captured_at, 3),
                StateRecord('蕾米埃尔-浮晖', captured_at, 50),
                StateRecord('自定义-Velina fan ever attempted', past, 1),
                StateRecord('自定义-Velina fan input returned', past, 1),
            ]
        )
        old_match = old_op.normal_scene.match_execution(captured_at)
        new_match = new_op.normal_scene.match_execution(captured_at)
        assert old_match is not None and 'Velina Ultimate when ready' in old_match.expr_display
        assert new_match is not None and 'Velina Ultimate when ready' in new_match.expr_display
    finally:
        old_op.dispose()
        new_op.dispose()
