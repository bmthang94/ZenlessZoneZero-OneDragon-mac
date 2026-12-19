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

from one_dragon.base.conditional_operation.state_recorder import (
    StateRecord,
    StateRecorder,
)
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
from zzz_od.application.battle_assistant.combo_editor.simulation import (
    Preview,
    serialize_step_result,
)
from zzz_od.application.battle_assistant.combo_editor.storage import (
    load_draft,
    save_new,
)
from zzz_od.application.battle_assistant.combo_editor.team_generator import (
    HOLD_IN_PROGRESS_FLAG,
    OPENER_COMPLETED_FLAG,
    compile_team_description,
    dump_preset_yaml,
    list_team_signals,
    load_team_description,
)
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.application.battle_assistant.combo_editor.trace_replay import (
    _hud_signals_from_fields,
    _reconstructable_signals_for_team,
)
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
MIYABI_DESC = Path(__file__).parent / 'fixtures' / 'miyabi_burnice_soukaku.combo.yml'
READY_RESERVE_DESC = TEAMS_DIR / 'remielle_ready_reserve.combo.yml'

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


def test_unknown_agent_id_suggests_one_close_registered_id_without_substituting() -> None:
    with pytest.raises(ValueError) as close_error:
        list_team_signals(['burnice'])
    close_message = str(close_error.value)
    assert close_message.startswith('team[1]: select a distinct registered agent_id.')
    assert "Did you mean 'burnice_white'?" in close_message

    with pytest.raises(ValueError) as unknown_error:
        list_team_signals(['zzz_no_such_agent'])
    assert 'team[1]: select a distinct registered agent_id.' in str(unknown_error.value)
    assert 'Did you mean' not in str(unknown_error.value)

    with pytest.raises(ValueError) as duplicate_error:
        list_team_signals(['burnice_white', 'burnice_white'])
    assert 'team[2]: select a distinct registered agent_id.' in str(duplicate_error.value)
    assert 'Did you mean' not in str(duplicate_error.value)

    assert list_team_signals(['burnice_white'])['team'][0]['agent_id'] == 'burnice_white'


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


def _preview_leaf_name(preview: Preview, result: object) -> str | None:
    path = getattr(result, 'path', ())
    if not path:
        return None
    handler = preview.scenes[path[0]].handlers[path[1]]
    for index in path[2:]:
        handler = handler.sub_handlers[index]
    return handler.display_name


def _velina_snapshot(
    windbloom: int,
    *,
    special_ready: bool = True,
    age: float = 0.01,
    radiance: int | None = 40,
    stock: int = 2,
) -> dict[str, tuple[float, int]]:
    signals = {
        '前台-维琳娜': (age, 1),
        '后台-1-蕾米埃尔': (age, 1),
        '后台-2-菲欧妮': (age, 1),
        '蕾米埃尔-虚曜': (age, stock),
        '维琳娜-风华': (age, windbloom),
    }
    if radiance is not None:
        signals['蕾米埃尔-浮晖'] = (age, radiance)
    if special_ready:
        signals['维琳娜-特殊技可用'] = (age, 1)
    return signals


def _phoenix_request_snapshot(age: float = 0.01, windbloom: int = 0) -> dict[str, tuple[float, int]]:
    return {
        '前台-菲欧妮': (age, 1),
        '后台-1-维琳娜': (age, 1),
        '后台-2-蕾米埃尔': (age, 1),
        '菲欧妮-燔焰': (age, 0),
        '维琳娜-风华': (age, windbloom),
        '维琳娜-特殊技可用': (age, 1),
    }


def _set_preview_flag(preview: Preview, name: str, *, age: float = 0.0) -> None:
    recorder = preview.flags.setdefault(name, StateRecorder(name))
    recorder.update_state_record(StateRecord(name, preview.clock - age))


WINDBLOOM = '维琳娜-风华'
EYE_MOVE_NAME = 'Eye of the Storm Windbloom spend'
EYE_RETRY_NAME = f'Retry a spend that left {EYE_MOVE_NAME}'
EYE_ATTEMPTED = '自定义-Velina eye_of_storm attempted'
EYE_EVER = '自定义-Velina eye_of_storm ever attempted'
EYE_RETURNED = '自定义-Velina eye_of_storm input returned'
EYE_REBUILD = '自定义-Velina rebuilding after missed assist'
PHOENIX_REVISITED = '自定义-Phoenix revisited'


def _assist_verify_description(
    *,
    retry_after: float = 4.0,
    still_present: dict[str, object] | None = None,
) -> dict[str, object]:
    wind_high: dict[str, object] = {'signal': WINDBLOOM, 'min': 90, 'max': 135}
    eye: dict[str, object] = {
        'id': 'eye_of_storm',
        'name': EYE_MOVE_NAME,
        'button': 'basic',
        'hold': 2.5,
        'per_visit': 1,
        'when': wind_high,
        'verify_spend': {
            'retry_after': retry_after,
            'still_present': still_present if still_present is not None else wind_high,
        },
        'assist_window': {
            'seconds': 3.0,
            'reverse_target': 'phoenix',
            'fallback_target': 'remielle',
            'confirm_return_seconds': 0.5,
            'low_gauge': {'signal': WINDBLOOM, 'min': 0, 'max': 89},
        },
        'rearm_when': {
            'when': {'signal': WINDBLOOM, 'min': 0, 'max': 60},
            'assist_ref': 'velina.eye_of_storm',
            'confirm_seconds': 0.5,
        },
        'post_delay': 0.2,
    }
    agents: dict[str, object] = {}
    for agent_id in ('remielle', 'phoenix'):
        agents[agent_id] = {
            'swap_in': {'signal': f'{agent_id}.special_ready'},
            'moves': [
                {
                    'id': 'builder',
                    'name': f'{agent_id} builder',
                    'button': 'special',
                    'per_visit': 1,
                    'when': {'signal': f'{agent_id}.special_ready'},
                }
            ],
        }
    agents['velina'] = {
        'swap_in': {
            'any_of': [
                {'signal': 'velina.special_ready'},
                wind_high,
            ]
        },
        'moves': [eye],
    }
    return {
        'schema_version': 1,
        'rotation_policy': 'ready_reserve',
        'team': ['remielle', 'phoenix', 'velina'],
        'intervals': {'routine_interval': 0.05},
        'agents': agents,
    }


def _velina_verify_snapshot(
    windbloom: int | None = 100,
    *,
    wind_age: float = 0.01,
    extra: dict[str, int] | None = None,
    front: str = 'velina',
) -> dict[str, tuple[float, int]]:
    names = {'remielle': '蕾米埃尔', 'phoenix': '菲欧妮', 'velina': '维琳娜'}
    order = ['remielle', 'phoenix', 'velina']
    front_idx = order.index(front)
    signals = {
        f'前台-{names[front]}': (0.01, 1),
        f'后台-1-{names[order[(front_idx + 1) % 3]]}': (0.01, 1),
        f'后台-2-{names[order[(front_idx + 2) % 3]]}': (0.01, 1),
        Battle.STATUS_OBSERVED_HUD.value: (0.01, 1),
    }
    if windbloom is not None:
        signals[WINDBLOOM] = (wind_age, windbloom)
    if extra:
        for name, value in extra.items():
            signals[name] = (0.01, value)
    return signals


def _complete_first_eye(preset: dict[str, object]) -> Preview:
    preview = Preview(preset)
    first = preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(preview, first) == EYE_MOVE_NAME
    return preview


def _eye_flag_times(preview: Preview) -> tuple[float, float]:
    return (
        preview.flags[EYE_ATTEMPTED].last_record_time,
        preview.flags[EYE_RETURNED].last_record_time,
    )


def _set_preview_clock_after_eye(preview: Preview, *, attempt_margin: float = 0.1, window_margin: float = 0.1) -> None:
    attempt_time, returned_time = _eye_flag_times(preview)
    preview.clock = max(attempt_time + 4.0 + attempt_margin, returned_time + 3.0 + window_margin)


def _assist_retry_leaf(preset: dict[str, object]) -> dict[str, object]:
    velina = next(
        handler for handler in preset['scenes'][0]['handlers'] if handler['debug_name'] == 'Velina'
    )
    return next(
        handler for handler in velina['sub_handlers'] if handler['debug_name'] == EYE_RETRY_NAME
    )


def test_assist_verify_spend_recovers_first_cycle_then_single_normal_retry() -> None:
    preset = compile_team_description(_assist_verify_description())
    preview = _complete_first_eye(preset)
    attempt_time, returned_time = _eye_flag_times(preview)
    ever_time = preview.flags[EYE_EVER].last_record_time

    _set_preview_clock_after_eye(preview)
    recovery = preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(preview, recovery) == EYE_RETRY_NAME
    assert recovery.operations == [
        {'op_name': '清除状态', 'state': EYE_ATTEMPTED},
        {'op_name': '设置状态', 'state': EYE_REBUILD},
        {'op_name': AtomicWait.OP_NAME, 'seconds': 0.1},
    ]
    assert all(not str(op.get('op_name', '')).startswith('按键-') for op in recovery.operations)
    assert preview.flags[EYE_ATTEMPTED].last_record_time == 0
    assert preview.flags[EYE_REBUILD].last_record_time > 0
    assert preview.flags[EYE_RETURNED].last_record_time == returned_time
    assert preview.flags[EYE_EVER].last_record_time == ever_time
    assert attempt_time > 0
    assert PHOENIX_REVISITED not in preview.flags

    second = preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(preview, second) == EYE_MOVE_NAME
    assert sum(op.get('op_name') == Battle.BTN_SWITCH_NORMAL_ATTACK.value for op in second.operations) == 1
    assert preview.flags[EYE_ATTEMPTED].last_record_time > attempt_time

    third = preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(preview, third) != EYE_MOVE_NAME
    assert all(op.get('op_name') != Battle.BTN_SWITCH_NORMAL_ATTACK.value for op in third.operations)


def test_assist_verify_spend_requires_both_attempt_and_window_clocks() -> None:
    preset = compile_team_description(_assist_verify_description())
    preview = _complete_first_eye(preset)
    _attempt_time, returned_time = _eye_flag_times(preview)

    preview.clock = returned_time + 3.0
    at_window_bound = preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(preview, at_window_bound) != EYE_RETRY_NAME
    assert preview.flags[EYE_ATTEMPTED].last_record_time > 0

    preview.clock = returned_time + 3.01
    after_window = preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(preview, after_window) == EYE_RETRY_NAME

    slow_raw = _assist_verify_description(retry_after=7.0)
    slow_preset = compile_team_description(slow_raw)
    slow_preview = _complete_first_eye(slow_preset)
    slow_attempt, slow_returned = _eye_flag_times(slow_preview)
    slow_preview.clock = slow_returned + 3.1
    too_early = slow_preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(slow_preview, too_early) != EYE_RETRY_NAME
    assert slow_preview.flags[EYE_ATTEMPTED].last_record_time == slow_attempt

    slow_preview.clock = slow_attempt + 7.0
    late_enough = slow_preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(slow_preview, late_enough) == EYE_RETRY_NAME


@pytest.mark.parametrize(
    ('windbloom', 'wind_age', 'extra', 'clear_returned'),
    [
        (100, 0.8, None, False),
        (None, 0.01, None, False),
        (20, 0.01, None, False),
        (0, 0.01, None, False),
        (100, 0.01, {ASSIST: 1}, False),
        (100, 0.01, {CHAIN: 1}, False),
        (100, 0.01, None, True),
    ],
    ids=['stale-high', 'missing-gauge', 'low-gauge', 'depleted-gauge', 'active-assist', 'active-chain', 'no-return-marker'],
)
def test_assist_verify_spend_does_not_fire_on_unsafe_evidence(
    windbloom: int | None,
    wind_age: float,
    extra: dict[str, int] | None,
    clear_returned: bool,
) -> None:
    preset = compile_team_description(_assist_verify_description())
    preview = _complete_first_eye(preset)
    attempt_time, _returned_time = _eye_flag_times(preview)
    if clear_returned:
        preview.flags[EYE_RETURNED].clear_state_record()
    _set_preview_clock_after_eye(preview)
    result = preview.step(
        _velina_verify_snapshot(windbloom, wind_age=wind_age, extra=extra),
        None,
    )
    assert _preview_leaf_name(preview, result) != EYE_RETRY_NAME
    assert preview.flags[EYE_ATTEMPTED].last_record_time == attempt_time
    assert preview.flags.get(EYE_REBUILD, StateRecorder(EYE_REBUILD)).last_record_time <= 0


def test_assist_verify_spend_requires_its_own_positive_still_present_evidence() -> None:
    raw = _assist_verify_description(
        still_present={'signal': WINDBLOOM, 'equals': 100},
    )
    preset = compile_team_description(raw)
    preview = _complete_first_eye(preset)
    _set_preview_clock_after_eye(preview)
    result = preview.step(_velina_verify_snapshot(95), None)
    assert _preview_leaf_name(preview, result) != EYE_RETRY_NAME
    assert preview.flags[EYE_ATTEMPTED].last_record_time > 0


def test_assist_verify_spend_leaf_preserves_latches_and_reuses_route_guards() -> None:
    preset = compile_team_description(_assist_verify_description())
    retry = _assist_retry_leaf(preset)
    states = retry['states']
    assert f'[{EYE_ATTEMPTED}, 4, 999999]' in states
    assert f'[{EYE_RETURNED}, 0, 999999]' in states
    assert f'![{EYE_RETURNED}, 0, 3]' in states
    assert f'[{WINDBLOOM}, 0, 0.45]{{90, 135}}' in states
    assert f'![{ASSIST}, 0, 0.45]' in states
    assert f'![{CHAIN}, 0, 0.45]' in states
    assert '![自定义-Ready reserve route active, 0, 3]' in states
    assert '![自定义-Ready reserve route cancelled, 0, 0.5]' in states
    assert f'![{HOLD_IN_PROGRESS_FLAG}, 0, 3]' in states
    assert PHOENIX_REVISITED not in states
    assert f'![{EYE_ATTEMPTED}, 0, 999999]' not in states
    assert retry['operations'] == [
        {'op_name': '清除状态', 'state': EYE_ATTEMPTED},
        {'op_name': '设置状态', 'state': EYE_REBUILD},
        {'op_name': AtomicWait.OP_NAME, 'seconds': 0.1},
    ]

    velina = next(
        handler for handler in preset['scenes'][0]['handlers'] if handler['debug_name'] == 'Velina'
    )
    normal = next(
        handler for handler in velina['sub_handlers'] if handler['debug_name'] == EYE_MOVE_NAME
    )
    assert f'![{EYE_ATTEMPTED}, 0, 999999]' in normal['states']
    assert PHOENIX_REVISITED in normal['states']
    names = [handler['debug_name'] for handler in velina['sub_handlers']]
    assert names.index(f'Recover via eligible Remielle after {EYE_MOVE_NAME}') < names.index(EYE_MOVE_NAME)
    assert names.index(f'Check Rearm {EYE_MOVE_NAME}') < names.index(EYE_MOVE_NAME)
    assert names.index(EYE_MOVE_NAME) < names.index(EYE_RETRY_NAME)


@pytest.mark.parametrize(
    ('mutation', 'message'),
    [
        (lambda move: move.update({'exit_handoff': {'target': 'phoenix'}}), 'cannot combine verify_spend with exit_handoff'),
        (lambda move: move.update({'per_visit': 2}), 'requires per_visit: 1'),
        (lambda move: move.pop('per_visit'), 'requires per_visit: 1'),
    ],
    ids=['exit-handoff', 'multi-attempt', 'missing-per-visit'],
)
def test_verify_spend_rejects_combinations_that_would_drop_it(mutation: object, message: str) -> None:
    raw = _assist_verify_description()
    eye = raw['agents']['velina']['moves'][0]
    mutation(eye)
    with pytest.raises(ValueError, match=r'agents\.velina\.moves\[1\]\.verify_spend') as exc:
        compile_team_description(raw)
    assert message in str(exc.value)


@pytest.mark.parametrize(
    ('guard_flag', 'age'),
    [
        ('自定义-Ready reserve route active', 1.0),
        ('自定义-Ready reserve route cancelled', 0.2),
        (HOLD_IN_PROGRESS_FLAG, 1.0),
    ],
    ids=['active-route', 'recent-cancellation', 'protected-hold'],
)
def test_assist_verify_spend_respects_route_cancellation_and_hold_guards(
    guard_flag: str, age: float
) -> None:
    preset = compile_team_description(_assist_verify_description())
    preview = _complete_first_eye(preset)
    _set_preview_clock_after_eye(preview)
    _set_preview_flag(preview, guard_flag, age=age)
    result = preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(preview, result) != EYE_RETRY_NAME
    assert preview.flags[EYE_ATTEMPTED].last_record_time > 0


@pytest.mark.parametrize(
    'mode',
    ['stale-hud', 'missing-hud', 'missing-front'],
)
def test_assist_verify_spend_requires_fresh_front_and_observed_hud(mode: str) -> None:
    preset = compile_team_description(_assist_verify_description())
    preview = _complete_first_eye(preset)
    _set_preview_clock_after_eye(preview)
    snapshot = _velina_verify_snapshot()
    if mode == 'stale-hud':
        snapshot[Battle.STATUS_OBSERVED_HUD.value] = (0.8, 1)
    elif mode == 'missing-hud':
        snapshot.pop(Battle.STATUS_OBSERVED_HUD.value)
    else:
        snapshot.pop('前台-维琳娜')
    result = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, result) != EYE_RETRY_NAME
    assert preview.flags[EYE_ATTEMPTED].last_record_time > 0


def test_soukaku_assist_verify_spend_works_without_reverse_target() -> None:
    vortex = '苍角-涡流'
    soukaku_move = {
        'id': 'fly_the_flag',
        'name': 'Fly the Flag',
        'button': 'special',
        'hold': 1.5,
        'per_visit': 1,
        'when': {'signal': vortex, 'equals': 3},
        'verify_spend': {
            'retry_after': 4.0,
            'still_present': {'signal': vortex, 'equals': 3},
        },
        'assist_window': {
            'seconds': 3.0,
            'fallback_target': 'hoshimi_miyabi',
            'confirm_return_seconds': 0.5,
            'low_gauge': {'signal': vortex, 'equals': 0},
        },
        'post_delay': 0.2,
    }
    raw = {
        'schema_version': 1,
        'rotation_policy': 'ready_reserve',
        'team': ['hoshimi_miyabi', 'soukaku'],
        'intervals': {'routine_interval': 0.05},
        'agents': {
            'hoshimi_miyabi': {
                'swap_in': {'signal': 'hoshimi_miyabi.special_ready'},
                'moves': [
                    {
                        'id': 'builder',
                        'name': 'Miyabi builder',
                        'button': 'special',
                        'per_visit': 1,
                        'when': {'signal': 'hoshimi_miyabi.special_ready'},
                    }
                ],
            },
            'soukaku': {
                'swap_in': {'signal': 'soukaku.special_ready'},
                'moves': [soukaku_move],
            },
        },
    }
    preset = compile_team_description(raw)
    parent = next(
        handler for handler in preset['scenes'][0]['handlers'] if handler['debug_name'] == 'Soukaku'
    )
    retry = next(
        handler
        for handler in parent['sub_handlers']
        if handler['debug_name'] == 'Retry a spend that left Fly the Flag'
    )
    assert 'revisited' not in retry['states']
    assert all('revisited' not in str(op) for op in retry['operations'])

    preview = Preview(preset)
    snapshot = {
        '前台-苍角': (0.01, 1),
        '后台-1-雅': (0.01, 1),
        Battle.STATUS_OBSERVED_HUD.value: (0.01, 1),
        vortex: (0.01, 3),
    }
    first = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, first) == 'Fly the Flag'
    attempted = '自定义-Soukaku fly_the_flag attempted'
    returned = '自定义-Soukaku fly_the_flag input returned'
    preview.clock = max(
        preview.flags[attempted].last_record_time + 4.1,
        preview.flags[returned].last_record_time + 3.1,
    )
    recovery = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, recovery) == 'Retry a spend that left Fly the Flag'
    second = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, second) == 'Fly the Flag'


def test_successful_reverse_return_still_confirms_without_spend_retry() -> None:
    preset = compile_team_description(_assist_verify_description())
    preview = _complete_first_eye(preset)

    observe = preview.step(_velina_verify_snapshot(0, front='phoenix'), None)
    assert _preview_leaf_name(preview, observe) == 'Observe Phoenix'
    preview.clock += 0.01
    check = preview.step(_velina_verify_snapshot(0, front='phoenix'), None)
    assert _preview_leaf_name(preview, check) == (
        f'Check Confirm Phoenix return after {EYE_MOVE_NAME}'
    )
    confirm = preview.step(_velina_verify_snapshot(0, front='phoenix'), None)
    assert _preview_leaf_name(preview, confirm) == (
        f'Confirm Phoenix return after {EYE_MOVE_NAME}'
    )
    assert preview.flags[PHOENIX_REVISITED].last_record_time > 0
    assert preview.flags[EYE_ATTEMPTED].last_record_time == 0
    assert preview.flags[EYE_RETURNED].last_record_time == 0
    assert preview.flags[EYE_EVER].last_record_time > 0

    preview.clock += 5.0
    later = preview.step(_velina_verify_snapshot(), None)
    assert _preview_leaf_name(preview, later) != EYE_RETRY_NAME


def test_low_gauge_assist_recovery_keeps_priority_over_spend_retry() -> None:
    preset = compile_team_description(_assist_verify_description())
    preview = _complete_first_eye(preset)
    _set_preview_clock_after_eye(preview)
    low_recovery = preview.step(
        _velina_verify_snapshot(0, extra={'蕾米埃尔-特殊技可用': 1}),
        None,
    )
    assert _preview_leaf_name(preview, low_recovery) == (
        f'Recover via eligible Remielle after {EYE_MOVE_NAME}'
    )
    assert any(op.get('op_name') == Battle.BTN_SWITCH_NEXT.value for op in low_recovery.operations)
    assert preview.flags[EYE_ATTEMPTED].last_record_time > 0


def test_verify_spend_gating_and_builder_handoff_order_are_stable() -> None:
    preset = compile_team_description(load_team_description(REMIELLE_DESC))
    parents = {
        handler['debug_name']: handler['sub_handlers']
        for handler in preset['scenes'][0]['handlers']
    }
    velina_names = [handler['debug_name'] for handler in parents['Velina']]
    assert velina_names == [
        'Settle after entry',
        'Velina Ultimate when ready',
        'Recover via eligible Remielle after Eye of the Storm',
        'Retry one missed Remielle recovery after Eye of the Storm',
        'Rearm Velina after a missed reverse assist',
        'Request Remielle on observed stock',
        'Check Request Remielle after depletion',
        'Request Remielle after depletion',
        'Discard Request Remielle after depletion',
        'Check Rearm after Windbloom falls',
        'Rearm after Windbloom falls',
        'Discard Rearm after Windbloom falls',
        'Eye of the Storm',
        'Build first Windbloom stage',
        'Retry first Windbloom stage',
        'Build second Windbloom stage',
        'Retry second Windbloom stage',
        'Build Velina energy after a missed reverse assist',
    ]
    phoenix_names = [handler['debug_name'] for handler in parents['Phoenix']]
    assert phoenix_names.index('Request Velina for setup') < phoenix_names.index('Try one Ascension')
    assert phoenix_names.index('Request Velina for setup') < phoenix_names.index('Try one ready Special')

    retries = {
        handler['debug_name']: handler
        for handler in parents['Velina']
        if handler['debug_name'] in ('Retry first Windbloom stage', 'Retry second Windbloom stage')
    }
    assert set(retries) == {'Retry first Windbloom stage', 'Retry second Windbloom stage'}
    phase_gate = (
        '(![自定义-Velina fan ever attempted, 0, 999999] | '
        '[自定义-Phoenix revisited, 0, 999999] | '
        '[自定义-Velina rebuilding after missed assist, 0, 999999])'
    )
    recent_return = '![自定义-Velina fan input returned, 0, 3]'
    quick_assist_block = f'![{ASSIST}, 0, 0.45]'
    expected_ranges = {'Retry first Windbloom stage': '{0, 44}', 'Retry second Windbloom stage': '{45, 89}'}
    for name, handler in retries.items():
        states = handler['states']
        move_id = 'ex_first' if name.endswith('first Windbloom stage') else 'ex_second'
        assert states.index(f'[自定义-Velina {move_id} attempted, 4, 999999]') == 0
        assert states.index(phase_gate) < states.index(recent_return)
        assert states.index(recent_return) < states.index('[维琳娜-特殊技可用, 0, 0.45]')
        assert states.index('[维琳娜-特殊技可用, 0, 0.45]') < states.index(expected_ranges[name])
        assert states.index(expected_ranges[name]) < states.index(quick_assist_block)
        assert handler['operations'] == [
            {'op_name': '清除状态', 'state': f'自定义-Velina {move_id} attempted'},
            {'op_name': AtomicWait.OP_NAME, 'seconds': 0.1},
        ]
        assert 'ultimate cooldown' not in states
        assert all('fan ever attempted' not in op.get('state', '') for op in handler['operations'])
        assert all('Phoenix revisited' not in op.get('state', '') for op in handler['operations'])

    remielle_retry = next(
        handler for handler in parents['Remielle'] if handler['debug_name'] == 'Retry a spend that left Voidflare'
    )
    assert remielle_retry['states'] == (
        '[自定义-Remielle spend attempted, 4, 999999]'
        ' & ![自定义-Remielle shift attempted, 0, 999999]'
        ' & [蕾米埃尔-虚曜, 0, 0.45]{1, 3}'
    )
    assert remielle_retry['operations'] == [
        {'op_name': '清除状态', 'state': '自定义-Remielle spend attempted'},
        {'op_name': AtomicWait.OP_NAME, 'seconds': 0.1},
    ]


@pytest.mark.parametrize(
    ('move_id', 'build_name', 'retry_name', 'windbloom'),
    [
        ('ex_first', 'Build first Windbloom stage', 'Retry first Windbloom stage', 0),
        ('ex_second', 'Build second Windbloom stage', 'Retry second Windbloom stage', 50),
    ],
)
def test_velina_verify_spend_retries_only_after_four_seconds_on_same_visit(
    move_id: str, build_name: str, retry_name: str, windbloom: int
) -> None:
    preview = Preview(compile_team_description(load_team_description(REMIELLE_DESC)))
    snapshot = _velina_snapshot(windbloom)

    first = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, first) == build_name
    flag_name = f'自定义-Velina {move_id} attempted'
    attempted_at = preview.flags[flag_name].last_record_time

    preview.clock = attempted_at + 3.9
    early = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, early) != retry_name

    _set_preview_flag(preview, '自定义-Velina ultimate cooldown', age=1.0)
    preview.clock = attempted_at + 4.0
    retry = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, retry) == retry_name
    assert preview.flags['自定义-Velina ultimate cooldown'].last_record_time > 0
    assert retry.operations == [
        {'op_name': '清除状态', 'state': flag_name},
        {'op_name': AtomicWait.OP_NAME, 'seconds': 0.1},
    ]

    retap = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, retap) == build_name
    assert any(op.get('op_name') == Battle.BTN_SWITCH_SPECIAL_ATTACK.value for op in retap.operations)

    advanced_values = (50, 95) if windbloom == 0 else (95,)
    for advanced in advanced_values:
        advanced_probe = Preview(compile_team_description(load_team_description(REMIELLE_DESC)))
        _set_preview_flag(advanced_probe, flag_name, age=5.0)
        advanced_result = advanced_probe.step(_velina_snapshot(advanced), None)
        assert _preview_leaf_name(advanced_probe, advanced_result) != retry_name

    unavailable_probe = Preview(compile_team_description(load_team_description(REMIELLE_DESC)))
    _set_preview_flag(unavailable_probe, flag_name, age=5.0)
    unavailable = unavailable_probe.step(_velina_snapshot(windbloom, special_ready=False), None)
    assert _preview_leaf_name(unavailable_probe, unavailable) != retry_name


def test_velina_verify_spend_respects_reverse_assist_cycle_phase() -> None:
    preview = Preview(compile_team_description(load_team_description(REMIELLE_DESC)))
    flag_name = '自定义-Velina ex_first attempted'
    attempted_at = preview.clock
    _set_preview_flag(preview, flag_name)
    _set_preview_flag(preview, '自定义-Velina fan ever attempted')
    _set_preview_flag(preview, '自定义-Velina fan input returned', age=4.0)
    preview.clock = attempted_at + 4.0

    out_of_phase = preview.step(_velina_snapshot(0), None)
    assert _preview_leaf_name(preview, out_of_phase) != 'Retry first Windbloom stage'

    preview.clock = attempted_at + 4.0
    _set_preview_flag(preview, '自定义-Phoenix revisited')
    revisited = preview.step(_velina_snapshot(0), None)
    assert _preview_leaf_name(preview, revisited) == 'Retry first Windbloom stage'

    rebuild_probe = Preview(compile_team_description(load_team_description(REMIELLE_DESC)))
    _set_preview_flag(rebuild_probe, flag_name)
    _set_preview_flag(rebuild_probe, '自定义-Velina fan ever attempted')
    _set_preview_flag(rebuild_probe, '自定义-Velina fan input returned', age=4.0)
    _set_preview_flag(rebuild_probe, '自定义-Velina rebuilding after missed assist')
    rebuild_probe.clock += 4.0
    rebuild = rebuild_probe.step(_velina_snapshot(0), None)
    assert _preview_leaf_name(rebuild_probe, rebuild) == 'Retry first Windbloom stage'


@pytest.mark.parametrize(
    ('move_id', 'build_name', 'windbloom'),
    [
        ('ex_first', 'Build first Windbloom stage', 0),
        ('ex_second', 'Build second Windbloom stage', 50),
    ],
)
def test_velina_confirmed_reentry_resets_failed_stage_without_four_second_wait(
    move_id: str, build_name: str, windbloom: int
) -> None:
    preview = Preview(compile_team_description(load_team_description(REMIELLE_DESC)))
    first = preview.step(_velina_snapshot(windbloom), None)
    assert _preview_leaf_name(preview, first) == build_name
    flag_name = f'自定义-Velina {move_id} attempted'
    attempted_at = preview.flags[flag_name].last_record_time

    # Phoenix was confirmed earlier, so the interrupted Chain visit does not observe it again.
    _set_preview_flag(preview, '自定义-Phoenix observed')
    _set_preview_flag(preview, '自定义-Velina ultimate cooldown', age=1.0)
    _set_preview_flag(preview, '自定义-Phoenix revisited', age=5.0)
    request = preview.step(_phoenix_request_snapshot(windbloom=windbloom), None)
    assert _preview_leaf_name(preview, request) == 'Request Velina for setup'
    _set_preview_flag(preview, '自定义-Velina fan ever attempted', age=10.0)

    unconfirmed = preview.step(_phoenix_request_snapshot(windbloom=windbloom), None)
    assert _preview_leaf_name(preview, unconfirmed) != 'Settle after entry'
    assert preview.flags[flag_name].last_record_time > 0

    entry = preview.step(_velina_snapshot(windbloom), None)
    assert _preview_leaf_name(preview, entry) == 'Settle after entry'
    elapsed_before_rebuild = preview.clock - attempted_at
    assert elapsed_before_rebuild < 4.0
    assert preview.flags[flag_name].last_record_time == 0
    assert preview.flags['自定义-Velina ultimate cooldown'].last_record_time > 0
    assert preview.flags['自定义-Velina fan ever attempted'].last_record_time > 0
    assert preview.flags['自定义-Phoenix revisited'].last_record_time > 0

    rebuilt = preview.step(_velina_snapshot(windbloom), None)
    assert _preview_leaf_name(preview, rebuilt) == build_name
    assert any(op.get('op_name') == Battle.BTN_SWITCH_SPECIAL_ATTACK.value for op in rebuilt.operations)


@pytest.mark.parametrize(
    ('mutator', 'pattern'),
    [
        (
            lambda d: (d['agents']['velina'].update(entry_mode='none', entry_reset_moves=['ex_first'])),
            r'agents\.velina\.entry_reset_moves',
        ),
        (
            lambda d: d['agents']['velina'].update(entry_reset_moves=['missing_move']),
            r'agents\.velina\.entry_reset_moves',
        ),
        (
            lambda d: d['agents']['velina'].update(entry_reset_moves=['ex_first', 'ex_first']),
            r'agents\.velina\.entry_reset_moves',
        ),
        (
            lambda d: d['agents']['velina'].update(entry_reset_moves=['ultimate']),
            r'agents\.velina\.entry_reset_moves',
        ),
        (
            lambda d: d['agents']['velina'].update(entry_reset_moves=['fan']),
            r'agents\.velina\.entry_reset_moves',
        ),
        (
            lambda d: d['agents']['remielle'].update(entry_reset_moves=['shift']),
            r'agents\.remielle\.entry_reset_moves',
        ),
    ],
    ids=['entry-none', 'unknown-id', 'duplicate-id', 'cooldown', 'assist-window', 'exit-handoff'],
)
def test_entry_reset_moves_validation_rejects_ineligible_moves(mutator: object, pattern: str) -> None:
    raw = deepcopy(load_team_description(REMIELLE_DESC))
    assert callable(mutator)
    mutator(raw)
    with pytest.raises(ValueError, match=pattern):
        compile_team_description(raw)


def _observe_velina_entry(preview: Preview, windbloom: int) -> None:
    for move_id in ('ex_first', 'ex_second'):
        _set_preview_flag(preview, f'自定义-Velina {move_id} attempted', age=1.0)
    _set_preview_flag(preview, '自定义-Velina requested')
    entry = preview.step(_velina_snapshot(windbloom), None)
    assert _preview_leaf_name(preview, entry) == 'Settle after entry'


@pytest.mark.parametrize(
    ('age', 'special_ready', 'radiance', 'expected'),
    [
        pytest.param(0.2, True, 40, 'Build first Windbloom stage', id='fresh-complete'),
        pytest.param(0.2, True, None, 'Build first Windbloom stage', id='fresh-incomplete-gauge'),
        pytest.param(0.2, False, 40, None, id='fresh-special-unavailable'),
        pytest.param(0.52, True, 40, None, id='routine-stale-complete'),
        pytest.param(0.52, True, None, None, id='routine-stale-incomplete-gauge'),
        pytest.param(0.8, True, 40, None, id='stale-complete'),
        pytest.param(0.8, True, None, None, id='stale-incomplete-gauge'),
    ],
)
def test_velina_post_reentry_snapshot_buckets_do_not_zero_fill_or_use_stale_hud(
    age: float, special_ready: bool, radiance: int | None, expected: str | None
) -> None:
    preview = Preview(compile_team_description(load_team_description(REMIELLE_DESC)))
    _observe_velina_entry(preview, 0)
    result = preview.step(
        _velina_snapshot(0, special_ready=special_ready, age=age, radiance=radiance, stock=2),
        None,
    )
    assert _preview_leaf_name(preview, result) == expected
    if radiance is None and expected is not None:
        assert _preview_leaf_name(preview, result) != 'Request Remielle after depletion'


OBSERVED_HUD = Battle.STATUS_OBSERVED_HUD.value
READY_AGENT_NAMES = {'remielle': '蕾米埃尔', 'phoenix': '菲欧妮', 'velina': '维琳娜'}


def _ready_snapshot(
    front: str,
    slot1: str,
    slot2: str | None = 'velina',
    *,
    age: float = 0.01,
    observed: bool = True,
    extra: dict[str, int] | None = None,
) -> dict[str, tuple[float, int]]:
    signals = {
        f'前台-{READY_AGENT_NAMES[front]}': (age, 1),
        f'后台-1-{READY_AGENT_NAMES[slot1]}': (age, 1),
        '蕾米埃尔-虚曜': (age, 0),
        '蕾米埃尔-浮晖': (age, 0),
        '菲欧妮-燔焰': (age, 0),
        '菲欧妮-升变': (age, 0),
        '维琳娜-风华': (age, 0),
    }
    if slot2 is not None:
        signals[f'后台-2-{READY_AGENT_NAMES[slot2]}'] = (age, 1)
    if observed:
        signals[OBSERVED_HUD] = (age, 1)
    for name, value in (extra or {}).items():
        signals[name] = (age, value)
    return signals


def _ready_preview() -> Preview:
    return Preview(compile_team_description(load_team_description(READY_RESERVE_DESC)))


def _ready_opener_description() -> dict[str, object]:
    raw = _minimal_ready_description(['remielle', 'phoenix'])
    raw['opener'] = [
        {
            'name': 'Prime Remielle opener',
            'agent': 'remielle',
            'button': 'basic',
            'post_delay': 0.1,
            'handoff_next': 1,
            'when': {'signal': '蕾米埃尔-虚曜', 'equals': 1},
        },
        {
            'name': 'Prime Phoenix opener',
            'agent': 'phoenix',
            'button': 'special',
            'post_delay': 0.1,
            'when': {'signal': 'phoenix.special_ready'},
        },
    ]
    return raw


def _opener_snapshot(
    front: str,
    slot1: str,
    *,
    observed_age: float | None,
    extra: dict[str, int],
) -> dict[str, tuple[float, int]]:
    signals = {
        f'前台-{READY_AGENT_NAMES[front]}': (0.01, 1),
        f'后台-1-{READY_AGENT_NAMES[slot1]}': (0.01, 1),
    }
    if observed_age is not None:
        signals[OBSERVED_HUD] = (observed_age, 1)
    for name, value in extra.items():
        signals[name] = (0.01, value)
    return signals


def test_ready_reserve_opener_waits_for_fresh_observed_hud_at_both_stages() -> None:
    preset = compile_team_description(_ready_opener_description())
    stage_flag = '自定义-Opener stage 1 done'
    for observed_age in (None, 0.6):
        preview = Preview(preset)
        blocked_first = preview.step(
            _opener_snapshot(
                'remielle',
                'phoenix',
                observed_age=observed_age,
                extra={'蕾米埃尔-虚曜': 1},
            ),
            None,
        )
        assert blocked_first.path == ()
        assert preview.flags.get(stage_flag, StateRecorder(stage_flag)).last_record_time <= 0

        first = preview.step(
            _opener_snapshot(
                'remielle',
                'phoenix',
                observed_age=0.01,
                extra={'蕾米埃尔-虚曜': 1},
            ),
            None,
        )
        assert _preview_leaf_name(preview, first) == 'Prime Remielle opener'
        assert preview.flags[stage_flag].last_record_time > 0

        blocked_second = preview.step(
            _opener_snapshot(
                'phoenix',
                'remielle',
                observed_age=observed_age,
                extra={'菲欧妮-特殊技可用': 1},
            ),
            None,
        )
        assert blocked_second.path == ()
        assert preview.flags.get(
            OPENER_COMPLETED_FLAG, StateRecorder(OPENER_COMPLETED_FLAG)
        ).last_record_time <= 0

        second = preview.step(
            _opener_snapshot(
                'phoenix',
                'remielle',
                observed_age=0.01,
                extra={'菲欧妮-特殊技可用': 1},
            ),
            None,
        )
        assert _preview_leaf_name(preview, second) == 'Prime Phoenix opener'
        assert preview.flags[OPENER_COMPLETED_FLAG].last_record_time > 0


def test_default_rotation_opener_remains_ungated_by_observed_hud() -> None:
    raw = _minimal_ready_description(['remielle', 'phoenix'])
    raw['rotation_policy'] = 'default'
    raw['opener'] = [
        {
            'name': 'Legacy opening mark',
            'agent': 'remielle',
            'button': 'basic',
            'post_delay': 0.1,
        }
    ]
    preset = compile_team_description(raw)
    preview = Preview(preset)
    result = preview.step({'前台-蕾米埃尔': (0.01, 1)}, None)
    assert _preview_leaf_name(preview, result) == 'Legacy opening mark'


def test_ready_reserve_preview_front_slot_priority_fallback_and_observed_gate() -> None:
    front_spend = {
        '蕾米埃尔-虚曜': 1,
        '菲欧妮-特殊技可用': 1,
    }
    preview = _ready_preview()
    result = preview.step(_ready_snapshot('remielle', 'phoenix', extra=front_spend), None)
    assert _preview_leaf_name(preview, result) == 'Spend observed Voidflare'

    both_ready = {
        '菲欧妮-特殊技可用': 1,
        '维琳娜-特殊技可用': 1,
    }
    preview = _ready_preview()
    result = preview.step(_ready_snapshot('remielle', 'phoenix', extra=both_ready), None)
    assert _preview_leaf_name(preview, result) == 'Route to ready Phoenix in slot 1'
    assert sum(op.get('op_name') == Battle.BTN_SWITCH_NEXT.value for op in result.operations) == 1

    preview = _ready_preview()
    result = preview.step(
        _ready_snapshot('remielle', 'phoenix', extra={'菲欧妮-特殊技可用': 1}), None
    )
    assert _preview_leaf_name(preview, result) == 'Route to ready Phoenix in slot 1'

    preview = _ready_preview()
    result = preview.step(
        _ready_snapshot('remielle', 'phoenix', extra={'维琳娜-特殊技可用': 1}), None
    )
    assert _preview_leaf_name(preview, result) == 'Route to Velina via Phoenix (hop 1)'
    assert sum(op.get('op_name') == Battle.BTN_SWITCH_NEXT.value for op in result.operations) == 1

    for front, slot1, slot2, fallback in (
        ('remielle', 'phoenix', 'velina', 'Basic attack while nothing else applies'),
        ('phoenix', 'velina', 'remielle', 'Build Pyre with Basic'),
        ('velina', 'remielle', 'phoenix', 'Velina Basic attack'),
    ):
        preview = _ready_preview()
        if front == 'phoenix':
            _set_preview_flag(preview, '自定义-Phoenix observed')
        result = preview.step(_ready_snapshot(front, slot1, slot2), None)
        assert _preview_leaf_name(preview, result) == fallback

    preview = _ready_preview()
    result = preview.step(
        _ready_snapshot('remielle', 'phoenix', extra={'菲欧妮-特殊技可用': 1}, age=0.6), None
    )
    assert result.path == ()
    result = preview.step(
        _ready_snapshot(
            'remielle', 'phoenix', observed=False, extra={'菲欧妮-特殊技可用': 1}
        ),
        None,
    )
    assert result.path == ()


def test_ready_reserve_preview_simulates_confirmed_two_hop_spends() -> None:
    preview = _ready_preview()
    velina_ready = {'维琳娜-特殊技可用': 1}
    first = preview.step(_ready_snapshot('remielle', 'phoenix', extra=velina_ready), None)
    assert _preview_leaf_name(preview, first) == 'Route to Velina via Phoenix (hop 1)'
    without_observation = _ready_snapshot('phoenix', 'velina', 'remielle', observed=False, extra=velina_ready)
    blocked = preview.step(without_observation, None)
    assert blocked.path == ()

    intermediate = preview.step(
        _ready_snapshot('phoenix', 'velina', 'remielle', extra=velina_ready), None
    )
    assert _preview_leaf_name(preview, intermediate) == 'Continue route via Phoenix to Velina (hop 2)'
    assert sum(op.get('op_name') == Battle.BTN_SWITCH_NEXT.value for op in intermediate.operations) == 1

    destination = preview.step(_ready_snapshot('velina', 'remielle', 'phoenix', extra=velina_ready), None)
    assert _preview_leaf_name(preview, destination) == 'Settle after entry'
    spend = preview.step(_ready_snapshot('velina', 'remielle', 'phoenix', extra=velina_ready), None)
    assert _preview_leaf_name(preview, spend) == 'Build first Windbloom stage'
    assert any(op.get('op_name') == Battle.BTN_SWITCH_SPECIAL_ATTACK.value for op in spend.operations)


def test_ready_reserve_eligibility_blocks_unspendable_swap_in_cases() -> None:
    preview = _ready_preview()
    remielle_partially_stocked = {
        '蕾米埃尔-虚曜': 2,
        '蕾米埃尔-浮晖': 40,
    }
    result = preview.step(_ready_snapshot('velina', 'remielle', 'phoenix', extra=remielle_partially_stocked), None)
    assert _preview_leaf_name(preview, result) == 'Velina Basic attack'

    preview = _ready_preview()
    pyre_without_anomaly = {'菲欧妮-燔焰': 100}
    result = preview.step(_ready_snapshot('remielle', 'phoenix', extra=pyre_without_anomaly), None)
    assert _preview_leaf_name(preview, result) == 'Basic attack while nothing else applies'

    preview = _ready_preview()
    _set_preview_flag(preview, '自定义-Phoenix ultimate cooldown')
    result = preview.step(
        _ready_snapshot('remielle', 'phoenix', extra={'菲欧妮-终结技可用': 1}), None
    )
    assert _preview_leaf_name(preview, result) == 'Basic attack while nothing else applies'

    preview = _ready_preview()
    _set_preview_flag(preview, '自定义-Velina fan ever attempted')
    result = preview.step(
        _ready_snapshot('remielle', 'phoenix', extra={'维琳娜-特殊技可用': 1}), None
    )
    assert _preview_leaf_name(preview, result) == 'Basic attack while nothing else applies'


def test_ready_reserve_hold_protection_blocks_swaps_and_flash_dodge() -> None:
    preview = _ready_preview()
    _set_preview_flag(preview, HOLD_IN_PROGRESS_FLAG)
    snapshot = _ready_snapshot(
        'remielle',
        'phoenix',
        extra={'菲欧妮-特殊技可用': 1, DODGE_YELLOW: 1, DODGE_RED: 1},
    )
    normal = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, normal) == 'Basic attack while nothing else applies'
    dodge = preview.step(snapshot, [DODGE_YELLOW])
    assert dodge.path == ()


def test_ready_reserve_chain_and_assist_handlers_cancel_route_intent() -> None:
    preset = compile_team_description(load_team_description(READY_RESERVE_DESC))
    route_flags = {
        '自定义-Ready reserve route active',
        '自定义-Route Phoenix via Remielle',
        '自定义-Route Velina via Remielle',
        '自定义-Route Remielle via Phoenix',
        '自定义-Route Velina via Phoenix',
        '自定义-Route Remielle via Velina',
        '自定义-Route Phoenix via Velina',
    }
    for trigger in (CHAIN, ASSIST):
        scene = next(scene for scene in preset['scenes'] if trigger in scene['triggers'])
        assert scene['handlers']
        for handler in scene['handlers']:
            operations = handler.get('operations', [])
            clears = {
                op.get('state') for op in operations
                if op.get('op_name') == '清除状态'
            }
            assert route_flags <= clears


def test_protected_declarative_presets_keep_exact_compiled_hashes() -> None:
    remielle = compile_team_description(load_team_description(REMIELLE_DESC))
    assert hashlib.sha256(dump_preset_yaml(remielle).encode('utf-8')).hexdigest() == (
        'f6bea5a8596c1a27f0c2cd753f35a2e5f8ef7e3f324dd13d19c472de7dccea57'
    )
    miyabi_raw = load_team_description(MIYABI_DESC)
    default_raw = deepcopy(miyabi_raw)
    default_raw['rotation_policy'] = 'default'
    assert dump_preset_yaml(compile_team_description(miyabi_raw)) == dump_preset_yaml(
        compile_team_description(default_raw)
    )
    assert hashlib.sha256(dump_preset_yaml(compile_team_description(miyabi_raw)).encode('utf-8')).hexdigest() == (
        '8ae67f2b75425a3f41066153b28c4a58780c7acd52f364e6559a90815d19234b'
    )


def test_ready_reserve_preset_passes_native_and_touch_validation() -> None:
    preset = compile_team_description(load_team_description(READY_RESERVE_DESC))
    validate_preset(preset)
    validate_touch_preset(preset)


def _explicit_velina_handoff_description() -> dict[str, object]:
    description: dict[str, object] = {
        'schema_version': 1,
        'team': ['remielle', 'phoenix', 'velina'],
        'agents': {},
    }
    agents = description['agents']
    assert isinstance(agents, dict)
    for agent_id in ('remielle', 'phoenix', 'velina'):
        agents[agent_id] = {
            'swap_in': {'signal': f'{agent_id}.ultimate_ready'},
            'moves': [],
        }
    remielle = agents['remielle']
    assert isinstance(remielle, dict)
    remielle['handoffs'] = [
        {
            'target': 'velina',
            'when': {'signal': 'velina.ultimate_ready'},
        }
    ]
    return description


def _explicit_handoff_leaf(preset: dict[str, object]) -> dict[str, object]:
    return next(
        handler
        for parent in preset['scenes'][0]['handlers']
        if parent['debug_name'] == 'Remielle'
        for handler in parent['sub_handlers']
        if handler['debug_name'] == 'Request Velina'
    )


def test_touch_validation_rejects_far_slot_handoff_but_nontouch_legacy_compiles() -> None:
    raw = _explicit_velina_handoff_description()
    raw['agents']['remielle']['handoffs'][0]['require_next_slot'] = False
    with pytest.raises(ValueError, match=r'agents\.remielle\.handoffs\[1\]\.require_next_slot'):
        compile_team_description(raw)

    legacy_preset = compile_team_description(raw, check_touch=False)
    handoff = _explicit_handoff_leaf(legacy_preset)
    assert '[后台-1-维琳娜' not in handoff['states']


@pytest.mark.parametrize('check_touch', [False, True], ids=['no-touch', 'touch'])
def test_ready_reserve_rejects_far_slot_handoff_regardless_of_touch(check_touch: bool) -> None:
    raw = deepcopy(load_team_description(READY_RESERVE_DESC))
    raw['agents']['phoenix']['handoffs'][0]['require_next_slot'] = False
    with pytest.raises(ValueError, match=r'agents\.phoenix\.handoffs\[1\]\.require_next_slot'):
        compile_team_description(raw, check_touch=check_touch)


def test_nonboolean_falsey_require_next_slot_cannot_bypass_validation() -> None:
    raw = _explicit_velina_handoff_description()
    raw['agents']['remielle']['handoffs'][0]['require_next_slot'] = 0
    with pytest.raises(ValueError, match='require_next_slot: choose true or false'):
        compile_team_description(raw, check_touch=False)


@pytest.mark.parametrize('mode', ['omitted', 'true'])
def test_require_next_slot_follows_reordered_slot_one_and_never_far_slot(mode: str) -> None:
    raw = _explicit_velina_handoff_description()
    if mode == 'true':
        raw['agents']['remielle']['handoffs'][0]['require_next_slot'] = True
    preset = compile_team_description(raw)
    assert '[后台-1-维琳娜' in _explicit_handoff_leaf(preset)['states']

    base = {
        '前台-蕾米埃尔': (0.01, 1),
        '维琳娜-终结技可用': (0.01, 1),
    }
    reordered = Preview(preset)
    result = reordered.step(
        {
            **base,
            '后台-1-维琳娜': (0.01, 1),
            '后台-2-菲欧妮': (0.01, 1),
        },
        None,
    )
    assert _preview_leaf_name(reordered, result) == 'Request Velina'
    assert sum(op.get('op_name') == Battle.BTN_SWITCH_NEXT.value for op in result.operations) == 1

    far = Preview(preset)
    far_result = far.step(
        {
            **base,
            '后台-1-菲欧妮': (0.01, 1),
            '后台-2-维琳娜': (0.01, 1),
        },
        None,
    )
    assert _preview_leaf_name(far, far_result) != 'Request Velina'
    assert all(op.get('op_name') != Battle.BTN_SWITCH_NEXT.value for op in far_result.operations)


@pytest.mark.parametrize(
    ('mutator', 'pattern'),
    [
        (lambda d: d.update(rotation_policy='sometimes'), r'description\.rotation_policy'),
        (lambda d: d['agents']['remielle'].update(auto_handoff=False), r'agents\.remielle\.auto_handoff'),
        (lambda d: d['agents']['phoenix'].pop('swap_in'), r'agents\.phoenix\.swap_in'),
        (lambda d: d['agents']['velina'].update(entry_mode='none'), r'agents\.velina\.entry_mode'),
        (
            lambda d: d['agents']['phoenix']['basic_fallback'].update(enabled=False),
            r'agents\.phoenix\.basic_fallback\.enabled',
        ),
        (
            lambda d: d['agents']['velina']['basic_fallback'].update(only_during_rebuild=True),
            r'agents\.velina\.basic_fallback\.only_during_rebuild',
        ),
        (
            lambda d: d['agents']['phoenix']['handoffs'][0].update(position='before_fallback'),
            r'agents\.phoenix\.handoffs\[1\]\.position',
        ),
        (
            lambda d: d['agents']['phoenix']['handoffs'][0].update(require_next_slot=False),
            r'agents\.phoenix\.handoffs\[1\]\.require_next_slot',
        ),
    ],
    ids=[
        'rotation-value', 'auto-handoff', 'missing-swap-in', 'entry-none',
        'fallback-disabled', 'fallback-rebuild-only', 'before-fallback', 'next-slot-disabled',
    ],
)
def test_ready_reserve_conflict_validation_cites_exact_paths(mutator: object, pattern: str) -> None:
    raw = deepcopy(load_team_description(READY_RESERVE_DESC))
    assert callable(mutator)
    mutator(raw)
    with pytest.raises(ValueError, match=pattern):
        compile_team_description(raw)


def _minimal_ready_description(team: list[str]) -> dict[str, object]:
    labels = {'remielle': 'Remielle', 'phoenix': 'Phoenix', 'velina': 'Velina'}
    return {
        'schema_version': 1,
        'name': 'Minimal ready reserve',
        'rotation_policy': 'ready_reserve',
        'team': team,
        'default_freshness': 0.45,
        'agents': {
            agent_id: {
                'label': labels[agent_id],
                'entry_mode': 'on_observe',
                'swap_in': {'signal': f'{agent_id}.special_ready'},
                'moves': [
                    {
                        'id': 'strike',
                        'name': f'{labels[agent_id]} ready strike',
                        'button': 'special',
                        'per_visit': 1,
                        'when': {'signal': f'{agent_id}.special_ready'},
                    }
                ],
                'basic_fallback': {'enabled': True, 'name': f'{labels[agent_id]} basic', 'post_delay': 0.1},
            }
            for agent_id in team
        },
    }


def test_ready_reserve_one_and_two_agent_teams_compile_and_simulate() -> None:
    one = compile_team_description(_minimal_ready_description(['remielle']))
    validate_preset(one)
    validate_touch_preset(one)
    assert '后台-2-' not in dump_preset_yaml(one)
    preview = Preview(one)
    result = preview.step({'前台-蕾米埃尔': (0.01, 1), OBSERVED_HUD: (0.01, 1)}, None)
    assert _preview_leaf_name(preview, result) == 'Remielle basic'

    two = compile_team_description(_minimal_ready_description(['remielle', 'phoenix']))
    validate_preset(two)
    validate_touch_preset(two)
    assert '后台-2-' not in dump_preset_yaml(two)
    preview = Preview(two)
    _set_preview_flag(preview, '自定义-Remielle observed')
    snapshot = {
        '前台-蕾米埃尔': (0.01, 1),
        '后台-1-菲欧妮': (0.01, 1),
        OBSERVED_HUD: (0.01, 1),
        '菲欧妮-特殊技可用': (0.01, 1),
    }
    result = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, result) == 'Route to ready Phoenix in slot 1'
    assert sum(op.get('op_name') == Battle.BTN_SWITCH_NEXT.value for op in result.operations) == 1


def test_simulate_serialization_separates_observed_signals_from_active_flags() -> None:
    preset = compile_team_description(load_team_description(READY_RESERVE_DESC))
    preview = Preview(preset)
    signals = _ready_snapshot('remielle', 'phoenix', extra={'菲欧妮-特殊技可用': 1})
    result = preview.step(signals, None)
    row = serialize_step_result(preview, preset, result, 0, observed_signals=signals)
    assert row['observed_signals'][OBSERVED_HUD] == {'age_seconds': 0.01, 'value': 1}
    assert row['observed_signals']['前台-蕾米埃尔'] == {'age_seconds': 0.01, 'value': 1}
    assert OBSERVED_HUD not in row['active_flags']
    assert '自定义-Phoenix requested' in row['active_flags']
    assert '自定义-Phoenix requested' not in row['observed_signals']


def test_trace_replay_observed_hud_requires_complete_expected_membership() -> None:
    assert OBSERVED_HUD in _reconstructable_signals_for_team(TEAM)
    valid = _hud_signals_from_fields(
        {'front': 'remielle', 'reserves': ('phoenix', 'velina')}, TEAM
    )
    assert valid[OBSERVED_HUD] == 1
    for reserves in (
        (),
        ('phoenix',),
        ('phoenix', None),
        ('phoenix', 'phoenix'),
        ('phoenix', 'remielle'),
        ('phoenix', 'velina', 'remielle'),
    ):
        signals = _hud_signals_from_fields({'front': 'remielle', 'reserves': reserves}, TEAM)
        assert OBSERVED_HUD not in signals
    wrong_front = _hud_signals_from_fields(
        {'front': 'miyabi', 'reserves': ('phoenix', 'velina')}, TEAM
    )
    assert OBSERVED_HUD not in wrong_front
    for fields in (
        {'front': 'remielle', 'reserves': ('phoenix', None)},
        {'front': 'remielle', 'reserves': None},
        {'front': 'remielle', 'reserves': ('phoenix', 'phoenix')},
        {'front': 'remielle', 'reserves': ('remielle', 'phoenix')},
    ):
        assert OBSERVED_HUD not in _hud_signals_from_fields(fields, None)


def test_ready_reserve_stage_two_eligibility_uses_min_interval() -> None:
    raw = _minimal_ready_description(['remielle', 'phoenix'])
    raw['agents']['remielle']['entry_mode'] = 'auto'
    phoenix_move = raw['agents']['phoenix']['moves'][0]
    phoenix_move['per_visit'] = 2
    phoenix_move['min_interval'] = 2.0
    phoenix_move['stage_names'] = ['First strike', 'Second strike']
    preset = compile_team_description(raw)
    route = next(
        handler
        for parent in preset['scenes'][0]['handlers']
        for handler in parent['sub_handlers']
        if handler['debug_name'] == 'Route to ready Phoenix in slot 1'
    )
    assert '[自定义-Phoenix strike 1 attempted, 2, 999999]' in route['states']

    preview = Preview(preset)
    _set_preview_flag(preview, '自定义-Remielle observed')
    snapshot = {
        '前台-蕾米埃尔': (0.01, 1),
        '后台-1-菲欧妮': (0.01, 1),
        OBSERVED_HUD: (0.01, 1),
        '菲欧妮-特殊技可用': (0.01, 1),
    }
    _set_preview_flag(preview, '自定义-Phoenix strike 1 attempted', age=0.5)
    result = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, result) == 'Remielle basic'

    preview = Preview(preset)
    _set_preview_flag(preview, '自定义-Remielle observed')
    _set_preview_flag(preview, '自定义-Phoenix strike 1 attempted', age=2.1)
    result = preview.step(snapshot, None)
    assert _preview_leaf_name(preview, result) == 'Route to ready Phoenix in slot 1'


def test_trace_replay_prompt_observed_signal_age_and_stale_touch_omission(tmp_path: Path) -> None:
    from zzz_od.application.battle_assistant.combo_editor.trace_replay import (
        replay_trace,
    )

    def line(event: str, **fields: object) -> str:
        rendered = ' '.join(f'{key}={value!r}' for key, value in fields.items())
        return f'[12:00:00.000] [trace_test.py 1] [INFO]: PlayCover trace {event} {rendered}'

    trace_file = tmp_path / 'prompt-replay.log'
    trace_file.write_text(
        '\n'.join(
            [
                line(
                    'hud_observed', captured_at=100.0, age_ms=10,
                    front='remielle', reserves=('phoenix', 'velina'),
                    voidflare=0, radiance=0, pyre=0, ascension=0, windbloom=0,
                ),
                line(
                    'prompt_observed', captured_at=102.0, status='recognized',
                    targets={'按键-连携技-右': ('菲欧妮', (1499, 876))},
                    team_observed_at=100.0, team_last_touch_at=-1,
                ),
                line(
                    'prompt_observed', captured_at=103.0, status='recognized',
                    targets={'按键-连携技-右': ('菲欧妮', (1499, 876))},
                    team_observed_at=100.0, team_last_touch_at=100.0,
                ),
            ]
        )
        + '\n',
        encoding='utf-8',
    )
    preset = compile_team_description(load_team_description(READY_RESERVE_DESC))
    report = replay_trace(trace_file, preset=preset)
    prompt_steps = [
        step for step in report['preset_replay']['steps']
        if step['source_event'] == 'prompt_observed'
    ]
    assert len(prompt_steps) == 2
    fresh_signals = prompt_steps[0]['observed_signals']
    assert fresh_signals[OBSERVED_HUD] == {'age_seconds': 2.0, 'value': 1}
    assert fresh_signals['前台-蕾米埃尔'] == {'age_seconds': 2.0, 'value': 1}
    stale_signals = prompt_steps[1]['observed_signals']
    assert OBSERVED_HUD not in stale_signals
    assert stale_signals['前台-蕾米埃尔'] == {'age_seconds': 3.0, 'value': 1}


def test_ready_reserve_expiry_boundary_and_cancel_suppression_compile() -> None:
    preset = compile_team_description(load_team_description(READY_RESERVE_DESC))
    leaves = [
        handler
        for parent in preset['scenes'][0]['handlers']
        for handler in parent['sub_handlers']
    ]
    hop = next(
        handler for handler in leaves
        if handler['debug_name'] == 'Continue route via Phoenix to Velina (hop 2)'
    )
    assert '[自定义-Route Velina via Phoenix, 0, 3]' in hop['states']
    assert '![自定义-Route Velina via Phoenix, 3, 999999]' in hop['states']

    cancel = next(
        handler for handler in leaves
        if handler['debug_name'] == 'Cancel stale route via Phoenix to Velina'
    )
    assert '[自定义-Route Velina via Phoenix, 3, 999999]' in cancel['states']
    assert {'op_name': '设置状态', 'state': '自定义-Ready reserve route cancelled'} in cancel['operations']

    route = next(
        handler for handler in leaves
        if handler['debug_name'] == 'Route to ready Velina in slot 1'
    )
    assert '![自定义-Ready reserve route cancelled, 0, 0.5]' in route['states']

    unaccepted = next(
        handler for handler in leaves
        if handler['debug_name'] == 'Cancel unaccepted route from Remielle to Velina via Phoenix'
    )
    assert '[自定义-Route Velina via Phoenix, 0, 3]' in unaccepted['states']
    assert '[自定义-Route Velina via Phoenix, 3, 999999]' in unaccepted['states']
    assert '[自定义-Route Velina via Phoenix, 0.45, 3]' not in unaccepted['states']


def test_trace_replay_front_only_snapshot_counts_as_a_one_agent_team() -> None:
    assert _hud_signals_from_fields(
        {'front': 'remielle', 'reserves': []}
    )[Battle.STATUS_OBSERVED_HUD.value] == 1
    complete = _hud_signals_from_fields(
        {'front': 'remielle', 'reserves': ['phoenix', 'velina']}
    )
    assert complete[Battle.STATUS_OBSERVED_HUD.value] == 1
