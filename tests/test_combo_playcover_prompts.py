"""Replay mobile prompt inputs without sending game or desktop input."""

from __future__ import annotations

import hashlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Event, Lock, current_thread
from threading import enumerate as threads
from types import SimpleNamespace
from typing import TYPE_CHECKING

import cv2
import numpy as np
import pytest
import yaml
from test_combo_hid_submission import Pipe
from test_combo_switch_confirmation import AGENTS, REJECT, frame, intercept, match
from test_combo_touch import TEAM, Trace, guarded
from test_combo_touch_cancel import FastWait, prepare_mouse

from one_dragon.base.conditional_operation import operator as conditional_operator
from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.operator import _QueuedTrigger
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.controller import macos_vhid, pc_controller_base
from one_dragon.base.geometry.point import Point
from one_dragon.base.geometry.rectangle import Rect
from one_dragon.base.screen.template_loader import TemplateLoader
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.combo_editor.remielle_automatic import (
    GUIDE_NAME,
    GUIDE_SHA256,
    PRESET_NAME,
    _chain_scene,
    derive_automatic_rotation,
)
from zzz_od.application.battle_assistant.combo_editor.storage import (
    load_draft,
    save_new,
)
from zzz_od.application.battle_assistant.combo_editor.team_generator import (
    compile_team_description,
    load_team_description,
)
from zzz_od.application.battle_assistant.combo_editor.touch import validate_touch_preset
from zzz_od.auto_battle import (
    auto_battle_context,
    auto_battle_operator,
    playcover_prompts,
)
from zzz_od.auto_battle.atomic_op import btn_common, btn_quick_assist, wait
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_dodge_context import YoloStateEventEnum
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle
from zzz_od.auto_battle.playcover_prompts import (
    PROMPT_CONFIRM_SECONDS,
    PromptAction,
    PromptSample,
    PromptTarget,
    PromptTiming,
    playcover_chain_time_available,
    recognize_playcover_assist,
    recognize_playcover_chain,
)
from zzz_od.controller import zzz_pc_controller
from zzz_od.game_data.agent import AgentEnum

if TYPE_CHECKING:
    from one_dragon.base.conditional_operation.execution_info import ExecutionInfo
    from one_dragon.base.conditional_operation.scene import Scene

SOURCE = Path(__file__).resolve().parents[1]
GUIDE = SOURCE / 'config/auto_battle' / f'{GUIDE_NAME}.yml'
REMIELLE_DESC = SOURCE / 'config' / 'combo_teams' / 'remielle_m2_phoenix_velina.combo.yml'
WINDOW = (41, 99, Rect(100, 100, 1271, 689))
ASSIST_POINT = Point(1720, 709)
CHAIN_LEFT = Point(421, 876)
CHAIN_RIGHT = Point(1499, 876)
ASSIST = Battle.STATUS_QUICK_ASSIST_READY.value
CHAIN = Battle.STATUS_CHAIN_READY.value
DODGE_YELLOW = YoloStateEventEnum.DODGE_YELLOW.value
DODGE_RED = YoloStateEventEnum.DODGE_RED.value
HOLD_IN_PROGRESS = '自定义-Hold in progress'
CANDIDATES = [(entry.value, None) for entry in (AgentEnum.REMIELLE, AgentEnum.PHOENIX, AgentEnum.VELINA)]


@pytest.fixture
def templates(monkeypatch: pytest.MonkeyPatch) -> TemplateLoader:
    loader = TemplateLoader()
    with monkeypatch.context() as patch:
        patch.setattr(os_utils, 'get_work_dir', lambda: str(SOURCE))
        for agent, _ in CANDIDATES:
            for key in agent.template_id_list:
                for prefix in ('avatar_chain_', 'avatar_quick_'):
                    assert loader.get_template('battle', prefix + key) is not None
    return loader


def assist_screen(templates: TemplateLoader, *, lit: bool = True) -> np.ndarray:
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    phoenix = templates.get_template('battle', 'avatar_quick_phoenix')
    screen[647:772, 1667:1773] = cv2.resize(phoenix.raw, (106, 125))
    if lit:
        cv2.ellipse(screen, (1720, 709), (72, 82), 0, 0, 360, (235, 90, 44), 7)
    return screen


def chain_screen(templates: TemplateLoader, left: str, right: str) -> np.ndarray:
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    for point, key in ((CHAIN_LEFT, left), (CHAIN_RIGHT, right)):
        template = templates.get_template('battle', f'avatar_chain_{key}')
        art = cv2.resize(template.raw, (126, 140))
        h, w = art.shape[:2]
        screen[point.y - h // 2:point.y - h // 2 + h, point.x - w // 2:point.x - w // 2 + w] = art
    return screen


@pytest.fixture
def replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Trace, Pipe]:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    monkeypatch.setattr(btn_common, 'time', SimpleNamespace(sleep=lambda _seconds: None))
    trace = Trace(monkeypatch)
    trace.battle.ctx.is_playcover_touch_ui = True
    monkeypatch.setattr(trace.controller, 'combat_prompt_viewport', lambda *_: WINDOW)
    pipe = Pipe(trace, monkeypatch)
    prepare_mouse(trace, monkeypatch, ASSIST_POINT, pipe.gate)
    monkeypatch.setattr(trace.controller, '_get_mac_virtual_hid_mouse', lambda: pipe.mouse)
    return trace, pipe


def observe_assist(trace: Trace, *, age: float = 0, name: str = TEAM[1]) -> float:
    when = time.time() - age
    trace.battle._playcover_prompts.observe(PromptSample(
        when, trace.battle.state_record_service.started_at,
        ((PromptAction.ASSIST, PromptTarget(name, ASSIST_POINT)),), WINDOW,
    ))
    return when


def prompt_run(trace: Trace, action: PromptAction = PromptAction.ASSIST) -> OperationExecutor:
    atom = trace.battle.atomic_op_factory.get_atomic_op(OperationDef(
        {'op_name': action.value, 'prompt_agent': TEAM[1]},
    ))
    return OperationExecutor([atom], time.time())


@pytest.fixture
def declarative(replay: tuple[Trace, Pipe], request: pytest.FixtureRequest) -> AutoBattleOperator:
    preset = compile_team_description(load_team_description(REMIELLE_DESC))
    name = 'Declarative Remielle prompt replay'
    assert save_new(name, preset) == name
    battle = replay[0].battle
    battle.last_check_in_battle = True
    operator = AutoBattleOperator(battle, 'auto_battle', name)
    battle.auto_op = operator
    operator.init()
    request.addfinalizer(operator.dispose)
    return operator


def observe_declarative_chain(trace: Trace, *, offer_age: float = 0.0) -> float:
    captured_at = frame(trace, 2)
    service = trace.battle.state_record_service
    offer_at = time.time() - offer_age
    assert trace.battle._playcover_prompts.observe(PromptSample(
        offer_at,
        service.started_at,
        ((PromptAction.CHAIN_RIGHT, PromptTarget(TEAM[1], CHAIN_RIGHT)),),
        WINDOW,
    ))
    observed_at = time.time()
    service.batch_update_states([
        StateRecord(CHAIN, observed_at),
        StateRecord(f'连携技-2-{TEAM[1]}', observed_at),
    ])
    return captured_at


def test_declarative_fresh_chain_writes_once_to_right_card(
    replay: tuple[Trace, Pipe], declarative: AutoBattleOperator,
) -> None:
    trace, pipe = replay
    observe_declarative_chain(trace)
    assert match(
        declarative, f'Chain from {TEAM[2]} to {TEAM[1]} on right', CHAIN
    ).run_async().result(timeout=3)
    assert pipe.writes == ['click 1 100']
    assert pipe.positions == [CHAIN_RIGHT.tuple()]

    assert prompt_run(trace, PromptAction.CHAIN_RIGHT).run_async().result(timeout=3)
    assert pipe.writes == ['click 1 100']
    assert pipe.positions == [CHAIN_RIGHT.tuple()]


@pytest.mark.parametrize(('team_age', 'offer_age'), [(1.103488, 0.137921), (2.459032, 0.157970)])
def test_recorded_chain_timings_skip_stale_team(
    replay: tuple[Trace, Pipe], declarative: AutoBattleOperator, team_age: float, offer_age: float,
) -> None:
    """Reproduce recorded ages and card identities with synthetic observations."""
    trace, pipe = replay
    frame(trace, 2)
    battle = trace.battle
    service = battle.state_record_service
    now = time.time()
    service.started_at = now - 10
    observed_at = now - team_age
    offer_at = now - offer_age
    team = battle.agent_context.team_info
    team.observed_at = observed_at
    team.last_touch_at = observed_at - 1
    service.batch_update_states([
        StateRecord(f'前台-{TEAM[2]}', observed_at),
        StateRecord(CHAIN, offer_at),
        StateRecord(f'连携技-1-{TEAM[1]}', offer_at),
        StateRecord(f'连携技-2-{TEAM[0]}', offer_at),
    ])
    tracker = battle._playcover_prompts
    assert tracker.observe(PromptSample(
        offer_at, service.started_at,
        ((PromptAction.CHAIN_LEFT, PromptTarget(TEAM[1], CHAIN_LEFT)),
         (PromptAction.CHAIN_RIGHT, PromptTarget(TEAM[0], CHAIN_RIGHT))), WINDOW,
    ))
    assert declarative.trigger_2_scene[CHAIN].match_execution(now) is None
    assert prompt_run(trace, PromptAction.CHAIN_LEFT).run_async().result(timeout=3)
    assert pipe.writes == []
    assert tracker.pending is None and not tracker.consumed


@pytest.mark.parametrize('case', ['stale-team', 'over-age-offer', 'unconfirmed-switch'])
def test_declarative_chain_preflight_rejections_write_nothing(
    replay: tuple[Trace, Pipe], declarative: AutoBattleOperator, case: str,
) -> None:
    trace, pipe = replay
    offer_age = {'stale-team': 0.25, 'over-age-offer': 0.656, 'unconfirmed-switch': 0.2}[case]
    captured_at = observe_declarative_chain(trace, offer_age=offer_age)
    team = trace.battle.agent_context.team_info
    if case == 'stale-team':
        team.observed_at = captured_at - 2.356
    elif case == 'unconfirmed-switch':
        team.last_touch_at = team.observed_at

    assert match(
        declarative, f'Chain from {TEAM[2]} to {TEAM[1]} on right', CHAIN
    ).run_async().result(timeout=3)
    assert pipe.writes == []
    tracker = trace.battle._playcover_prompts
    assert tracker.pending is None and not tracker.consumed


@pytest.mark.parametrize('case', ['stale-front', 'stale-card', 'withheld-front-after-touch-switch'])
def test_declarative_chain_rule_match_rejects_stale_front_stale_card_and_withheld_switch(
    replay: tuple[Trace, Pipe], declarative: AutoBattleOperator, case: str,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service
    chain_scene = declarative.trigger_2_scene[CHAIN]

    if case == 'withheld-front-after-touch-switch':
        frame_at = frame(trace, 2)
        started = frame_at + 0.05
        order = trace.battle.agent_context.team_info.agent_list
        rotated_order = order[1:] + order[:1]
        records = trace.battle.agent_context.finish_next_input(
            started, rotated_order, touch=True, check_agent=True
        )
        assert not any(
            record.state_name.startswith('前台-') and not record.is_clear for record in records
        )
        service.batch_update_states(records)
        now = frame_at + 0.9
        assert service.get_state_recorder(f'前台-{TEAM[2]}').last_record_time == 0
        card_age = 0.10
    else:
        frame(trace, 2)
        now = time.time()
        front_age = 2.356 if case == 'stale-front' else 0.20
        card_age = 0.25 if case == 'stale-front' else 0.50
        service.batch_update_states([
            StateRecord(f'前台-{TEAM[2]}', now - front_age),
        ])

    service.batch_update_states([
        StateRecord(f'连携技-2-{TEAM[1]}', now - card_age),
        StateRecord(CHAIN, now - min(card_age, 0.20)),
    ])

    assert chain_scene.match_execution(now) is None
    if case == 'stale-front':
        declarative._trigger_scene(CHAIN)
        time.sleep(0.05)
    assert pipe.writes == []


def test_declarative_cancelled_chain_writes_nothing(
    replay: tuple[Trace, Pipe], declarative: AutoBattleOperator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, pipe = replay
    observe_declarative_chain(trace)
    entered = pipe.block_command(monkeypatch)
    with pipe.mouse._lock:
        run = match(declarative, f'Chain from {TEAM[2]} to {TEAM[1]} on right', CHAIN)
        result = run.run_async()
        assert entered.wait(2)
        run.stop()
    result.result(timeout=3)
    assert pipe.writes == []
    tracker = trace.battle._playcover_prompts
    assert tracker.pending is None and not tracker.consumed


def test_declarative_rejected_chain_clear_and_fresh_hud_unblocks_normal_scene(
    replay: tuple[Trace, Pipe], declarative: AutoBattleOperator,
) -> None:
    trace, pipe = replay
    captured_at = observe_declarative_chain(trace, offer_age=0.25)
    team = trace.battle.agent_context.team_info
    team.observed_at = captured_at - 2.356
    assert match(
        declarative, f'Chain from {TEAM[2]} to {TEAM[1]} on right', CHAIN
    ).run_async().result(timeout=3)
    assert pipe.writes == []

    tracker = trace.battle._playcover_prompts
    service = trace.battle.state_record_service
    cleared_at = time.time()
    assert tracker.observe(PromptSample(cleared_at, service.started_at, (), WINDOW))
    service.batch_update_states([
        StateRecord(CHAIN, cleared_at, is_clear=True),
        StateRecord(f'连携技-2-{TEAM[1]}', cleared_at, is_clear=True),
    ])

    resumed_at = frame(trace, 2)
    with tracker.lock:
        assert tracker.accept_battle_hud(resumed_at, time.time(), has_assist=False)
    service.batch_update_states([
        StateRecord('维琳娜-风华', resumed_at, 0),
        StateRecord('维琳娜-特殊技可用', resumed_at, 1),
        StateRecord(Battle.PLAYCOVER_MISSED_CHAIN_HUD.value, resumed_at),
    ])
    recovered = declarative.normal_scene.match_execution(time.time())
    assert recovered is not None and 'Build first Windbloom stage' in recovered.expr_display


@pytest.mark.parametrize('reason', ['stale', 'future', 'wrong', 'locked', 'cancelled', 'changed_window', 'expired_at_write'])
def test_invalid_assist_never_writes(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, reason: str,
) -> None:
    trace, pipe = replay
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    frame(trace, 2)
    observe_assist(
        trace,
        age=1 if reason == 'stale' else -1 if reason == 'future' else 0,
        name=TEAM[0] if reason == 'wrong' else TEAM[1],
    )
    if reason == 'locked':
        trace.controller._touch_held = True
    if reason == 'changed_window':
        monkeypatch.setattr(trace.controller, 'combat_prompt_viewport', lambda: (42, 99, WINDOW[2]))
    if reason in ('cancelled', 'expired_at_write'):
        entered = pipe.block_command(monkeypatch)
    run = prompt_run(trace)
    with pipe.mouse._lock:
        result = run.run_async()
        if reason == 'expired_at_write':
            assert entered.wait(2)
            trace.battle._playcover_prompts.observe(PromptSample(time.time(), 0))
        elif reason == 'cancelled':
            assert entered.wait(2)
            run.stop()
    result.result(timeout=3)
    if reason == 'locked':
        trace.controller._touch_held = False
    assert pipe.writes == []
    expected = {
        'stale': 'no_fresh_offer', 'future': 'no_fresh_offer', 'wrong': 'no_fresh_offer',
        'locked': 'guard_not_reached', 'cancelled': 'guard_not_reached', 'changed_window': 'viewport_changed',
        'expired_at_write': 'no_current_offer',
    }
    outcomes = [line for line in caplog.messages if line.startswith('PlayCover trace prompt_')]
    assert len(outcomes) == 1 and outcomes[0].startswith('PlayCover trace prompt_rejected ')
    assert f'reason={expected[reason]!r}' in outcomes[0]


@pytest.mark.parametrize(('action', 'point'), [
    (PromptAction.ASSIST, ASSIST_POINT), (PromptAction.CHAIN_RIGHT, CHAIN_RIGHT),
])
@pytest.mark.parametrize(('write_at', 'refresh_slot', 'allowed'), [
    pytest.param(1.799, None, True, id='fresh'),
    pytest.param(1.8, None, True, id='age-limit'),
    pytest.param(1.801, None, False, id='stale'),
    pytest.param(1.84, 2, True, id='refreshed-same-order'),
    pytest.param(1.84, 0, False, id='refreshed-different-order'),
])
def test_prompt_rechecks_team_at_command_lock(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, action: PromptAction,
    point: Point, write_at: float, refresh_slot: int | None, allowed: bool,
) -> None:
    trace, pipe = replay
    team = trace.battle.agent_context.team_info
    tracker = trace.battle._playcover_prompts
    logged: list[tuple[str, dict[str, object]]] = []

    def record(event: str, **fields: object) -> None:
        assert not pipe.mouse._lock.locked()
        assert not tracker.lock.locked()
        assert not team.update_agent_lock.locked()
        logged.append((event, fields))

    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    monkeypatch.setattr(auto_battle_context, 'trace_playcover', record)
    clock = SimpleNamespace(now=1.51)
    wall_time = SimpleNamespace(time=lambda: clock.now)
    monkeypatch.setattr(auto_battle_context, 'time', wall_time)
    monkeypatch.setattr(macos_vhid, 'time', wall_time)

    def observe_team(slot: int, captured_at: float) -> None:
        agents = [(AGENTS[name], None) for name in TEAM[slot:] + TEAM[:slot]]
        assert team.update_agent_list(agents, [0] * 3, [0] * 3, [0] * 3, captured_at)

    def observe_offer(captured_at: float) -> None:
        assert tracker.observe(PromptSample(captured_at, 0, ((action, PromptTarget(TEAM[1], point)),), WINDOW))

    observe_team(2, 1.0)
    observe_offer(1.49)
    entered = pipe.block_command(monkeypatch)
    with pipe.mouse._lock:
        result = prompt_run(trace, action).run_async()
        assert entered.wait(2)
        if refresh_slot is not None:
            observe_team(refresh_slot, 1.75)
        clock.now = write_at
    result.result(timeout=3)

    event, fields = logged[0]
    team_captured_at = 1.0 if refresh_slot is None else 1.75
    assert fields['preflight'] == {
        'checked_at': 1.51, 'offer_captured_at': 1.49, 'offer_age_ms': 20,
        'team_observed_at': 1.0, 'team_last_touch_at': -1, 'team_age_ms': 510,
    }
    assert fields['guard'] == {
        'checked_at': write_at, 'offer_captured_at': 1.49, 'offer_age_ms': round((write_at - 1.49) * 1000),
        'team_observed_at': team_captured_at, 'team_last_touch_at': -1,
        'team_age_ms': round((write_at - team_captured_at) * 1000),
    }
    assert event == ('prompt_input' if allowed else 'prompt_rejected')
    if not allowed:
        assert fields['phase'] == 'hid_guard'
        assert fields['reason'] == ('stale_team' if refresh_slot is None else 'lineup_changed')
        assert pipe.writes == []
        assert tracker.pending is None and not tracker.consumed
        assert team.last_touch_at == trace.battle.state_record_service.last_touch_at == -1
        clock.now = 2.0
        observe_team(2 if refresh_slot is None else refresh_slot, clock.now)
        observe_offer(clock.now)
        assert prompt_run(trace, action).run_async().result(timeout=3)

    assert tracker.consumed and tracker.pending == (TEAM[1], clock.now)
    assert prompt_run(trace, action).run_async().result(timeout=3)
    assert pipe.writes == ['click 1 100']
    assert pipe.positions == [point.tuple()]


def test_chain_trace_keeps_latest_team_timestamp_when_no_branch_matches(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, templates: TemplateLoader,
    caplog: pytest.LogCaptureFixture,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    name = 'Chain trace replay'
    save_new(name, {'team_list': [TEAM], 'scenes': [_chain_scene()]})
    op = AutoBattleOperator(battle, 'auto_battle', name)
    op.init()
    battle.state_record_service.unregister_operator(op)
    battle.ctx.template_loader = templates
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    logged: list[tuple[str, dict[str, object]]] = []

    def record(event: str, **fields: object) -> None:
        assert not op._task_lock.locked()
        logged.append((event, fields))

    monkeypatch.setattr(auto_battle_context, 'trace_playcover', record)
    monkeypatch.setattr(auto_battle_operator, 'trace_playcover', record)
    observed_at = time.time() - .95
    team = battle.agent_context.team_info
    lineup = [(AGENTS[agent_name], None) for agent_name in TEAM]
    for captured_at in (observed_at - .2, observed_at):
        assert team.update_agent_list(lineup, [0] * 3, [0] * 3, [0] * 3, captured_at)
        battle.agent_context._record_trace_hud(lineup, [], captured_at, None)
    assert sum(line.startswith('PlayCover trace hud_observed ') for line in caplog.messages) == 1
    battle.state_record_service.batch_update_states(battle.agent_context._get_agent_state_records(observed_at))
    screen = chain_screen(templates, 'velina', 'phoenix')
    screen[869:886, 835:1085] = (211, 106, 42)
    captured_at = time.time()
    try:
        battle._observe_playcover_prompts(screen, captured_at, in_battle=False)
        op.is_running = True
        trigger = battle.state_record_service.latest_trace_record(CHAIN)
        assert trigger is not None
        queued = _QueuedTrigger(op._run_stop, trigger, False)
        op._trigger_scene(CHAIN, queued)
        op._trigger_scene(CHAIN, queued)
    finally:
        op.dispose()
    assert pipe.writes == []
    assert [event for event, _ in logged] == ['prompt_observed', 'prompt_rejected']
    for _, fields in logged:
        assert fields['team_observed_at'] == observed_at
        assert fields['team_last_touch_at'] == -1
        assert fields['offer_captured_at'] == captured_at
        assert fields['team_age_ms'] >= 950
    assert logged[1][1]['phase'] == 'rule_match'
    assert logged[1][1]['reason'] == 'no_matching_branch'
    assert logged[1][1]['trigger_captured_at'] == captured_at
    assert logged[1][1]['chain_offer_status'] == 'present_fresh'
    assert logged[1][1]['chain_team_time_status'] == 'stale_or_future'
    assert logged[1][1]['chain_card_age_status'] == 'fresh'


@pytest.mark.parametrize(
    ('case', 'offer_status', 'team_status', 'card_status'),
    [
        ('fresh', 'present_fresh', 'fresh_after_touch', 'fresh'),
        ('stale', 'present_fresh', 'stale_or_future', 'fresh'),
        ('touch', 'present_fresh', 'not_after_touch', 'fresh'),
        ('later_touch', 'present_fresh', 'uncertain', 'fresh'),
        ('expired', 'expired_or_future', 'fresh_after_touch', 'expired_or_future'),
        ('card_expired', 'present_fresh', 'fresh_after_touch', 'expired_or_future'),
        ('missing', 'missing', 'uncertain', 'uncertain'),
        ('different_sample', 'uncertain', 'uncertain', 'uncertain'),
        ('no_trigger', 'uncertain', 'uncertain', 'uncertain'),
        ('consumed', 'unavailable', 'fresh_after_touch', 'fresh'),
    ],
)
def test_chain_miss_trace_reports_only_matching_observation_facts(
    replay: tuple[Trace, Pipe], declarative: AutoBattleOperator, case: str,
    offer_status: str, team_status: str, card_status: str,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    frame(trace, 2)
    now = time.time()
    service = battle.state_record_service
    service.started_at = now - 5
    team = battle.agent_context.team_info
    observed = now - (1 if case == 'stale' else 0.1)
    touched = observed if case == 'touch' else observed - 1
    team.observed_at, team.last_touch_at = observed, touched
    offer = now - (0.7 if case == 'expired' else 0.5 if case == 'card_expired' else 0.05)
    sample = PromptSample(offer, service.started_at,
                          ((PromptAction.CHAIN_LEFT, PromptTarget(TEAM[1], CHAIN_LEFT)),),
                          WINDOW, (observed, touched))
    tracker = battle._playcover_prompts
    if case != 'missing':
        assert tracker.observe(sample)
    if case == 'consumed':
        tracker.consumed = True
    if case == 'later_touch':
        team.last_touch_at = now
    trigger = None if case == 'no_trigger' else StateRecord(CHAIN, offer + (0.01 if case == 'different_sample' else 0))
    evidence = declarative._chain_miss_evidence(PromptTiming(now, offer, (observed, touched)), trigger)
    assert evidence == {'chain_offer_status': offer_status, 'chain_team_time_status': team_status,
                        'chain_card_age_status': card_status}
    assert pipe.writes == []


def test_chain_trace_disabled_does_not_log_or_change_input(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv('OD_PLAYCOVER_TRACE', raising=False)
    trace, pipe = replay
    position = pc_controller_base.pyautogui.position
    reads = []

    def record_position() -> Point:
        reads.append(True)
        return position()

    monkeypatch.setattr(pc_controller_base.pyautogui, 'position', record_position)
    captured_at = frame(trace, 2)
    tracker = trace.battle._playcover_prompts
    assert tracker.observe(PromptSample(
        captured_at, 0, ((PromptAction.CHAIN_RIGHT, PromptTarget(TEAM[1], CHAIN_RIGHT)),), WINDOW,
    ))
    assert prompt_run(trace, PromptAction.CHAIN_RIGHT).run_async().result(timeout=3)
    assert pipe.writes == ['click 1 100']
    assert len(reads) == 2  # Final validation and the fake pipe's write record.
    assert not any(line.startswith('PlayCover trace ') for line in caplog.messages)


@pytest.mark.parametrize('cursor_moved', [False, True])
def test_chain_checks_cursor_after_waiting_for_hid(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, cursor_moved: bool,
) -> None:
    trace, pipe = replay
    captured_at = frame(trace, 2)
    tracker = trace.battle._playcover_prompts
    assert tracker.observe(PromptSample(
        captured_at, 0, ((PromptAction.CHAIN_RIGHT, PromptTarget(TEAM[1], CHAIN_RIGHT)),), WINDOW,
    ))
    entered = pipe.block_command(monkeypatch)
    pauses: list[float] = []
    monkeypatch.setattr(pc_controller_base, 'time', SimpleNamespace(sleep=pauses.append))
    with pipe.mouse._lock:
        run = prompt_run(trace, PromptAction.CHAIN_RIGHT).run_async()
        assert entered.wait(2)
        if cursor_moved:
            pc_controller_base.pyautogui.moveTo(CHAIN_RIGHT.x + 12, CHAIN_RIGHT.y)
    run.result(timeout=3)
    assert pauses == []
    assert pipe.writes == ([] if cursor_moved else ['click 1 100'])
    assert tracker.consumed is not cursor_moved


@pytest.mark.parametrize(('action', 'point'), [
    (PromptAction.ASSIST, ASSIST_POINT), (PromptAction.CHAIN_LEFT, CHAIN_LEFT),
])
@pytest.mark.parametrize(('condition', 'reason'), [
    ('delivered', None), ('pending', 'cursor_mismatch'), ('moved', 'cursor_mismatch'),
    ('unreadable', 'cursor_unreadable'), ('expired', 'expired'),
])
def test_prompt_traces_nudge_delivery_before_final_check(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, action: PromptAction,
    point: Point, condition: str, reason: str | None,
) -> None:
    trace, pipe = replay
    tracker = trace.battle._playcover_prompts
    desktop = Point(100 + int(point.x * 1171 / 1920), 100 + int(point.y * 589 / 1080))
    team_at = frame(trace, 2)
    assist = action is PromptAction.ASSIST
    captured_at = team_at if assist else team_at + .453
    clock = SimpleNamespace(now=team_at + (.338 if assist else .724))
    if condition == 'expired':
        reason = 'offer_changed_or_expired' if assist else 'stale_team'
        viewport_delay = .313 if assist else .085
    else:
        viewport_delay = .146 if assist else .018
    elapsed = SimpleNamespace(time=lambda: clock.now)
    monkeypatch.setattr(auto_battle_context, 'time', elapsed)
    monkeypatch.setattr(macos_vhid, 'time', elapsed)
    monkeypatch.setattr(macos_vhid, 'monotonic', lambda: clock.now)
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    monkeypatch.setattr(trace.controller.game_win, 'game2win_pos', lambda _pos: desktop)
    monkeypatch.setattr(pipe.mouse, 'nudge_cursor', macos_vhid.MacVirtualHIDMouse.nudge_cursor.__get__(pipe.mouse))
    assert tracker.observe(PromptSample(
        captured_at, 0, ((action, PromptTarget(TEAM[1], point)),), WINDOW,
    ))
    logs = []

    def record(event: str, **fields: object) -> None:
        assert not pipe.mouse._lock.locked()
        logs.append((event, fields))

    monkeypatch.setattr(auto_battle_context, 'trace_playcover', record)
    applied = pc_controller_base.pyautogui.moveTo
    original_position = pc_controller_base.pyautogui.position
    lines = []
    original_write = pipe.write
    checked_viewport = False

    def read_cursor() -> Point:
        if checked_viewport and condition == 'unreadable':
            raise OSError('cursor is unavailable')
        return original_position()

    def write(line: str) -> int:
        command = line.strip()
        lines.append(command)
        if command == 'move -1 0':
            applied(desktop.x - 1, desktop.y)
        elif command != 'move 1 0':
            original_write(line)
        return len(line)

    def viewport() -> tuple[int, int, Rect]:
        nonlocal checked_viewport
        checked_viewport = True
        clock.now += viewport_delay
        if condition in ('delivered', 'expired'):
            applied(*desktop.tuple())
        elif condition == 'moved':
            applied(70, 50)
        return WINDOW

    monkeypatch.setattr(pc_controller_base.pyautogui, 'position', read_cursor)
    monkeypatch.setattr(pipe, 'write', write)
    monkeypatch.setattr(trace.controller, 'combat_prompt_viewport', viewport)

    assert prompt_run(trace, action).run_async().result(timeout=3)
    assert lines == ['move -1 0', 'move 1 0'] + ([] if reason else ['click 1 100'])
    assert tracker.consumed == (reason is None)
    assert (tracker.pending is not None) == (reason is None)
    event, fields = logs[-1]
    details = fields['cursor']
    assert fields['live_viewport_matches']
    assert details['units'] == 'desktop_points'
    assert details['expected'] == desktop.tuple()
    final_position = {
        'pending': (desktop.x - 1, desktop.y), 'moved': (70, 50), 'unreadable': None,
    }.get(condition, desktop.tuple())
    assert details['observed'] == {
        'after_move': desktop.tuple(), 'after_nudge': (desktop.x - 1, desktop.y),
        'cursor_guard': final_position,
    }
    times = details['elapsed_ms']
    assert times['after_move'] <= times['nudge_left_ack'] <= times['nudge_right_ack'] <= times['after_nudge']
    assert times['after_nudge'] <= times['hid_locked'] <= times['viewport_guard'] <= times['cursor_guard']
    assert times['cursor_guard'] - times['viewport_guard'] == pytest.approx(viewport_delay * 1000)
    if reason is None:
        assert event == 'prompt_input'
        assert pipe.writes == ['click 1 100']
        assert times['cursor_guard'] <= times['observation_guard'] <= times['write_attempt'] <= times['click_ack']
        assert prompt_run(trace, action).run_async().result(timeout=3)
        assert pipe.writes == ['click 1 100']
    else:
        assert event == 'prompt_rejected'
        assert fields['reason'] == reason
        assert 'write_attempt' not in times


@pytest.mark.parametrize('position', [None, (-2270.00390625, 515.99609375)])
def test_mac_cursor_reader_preserves_quartz_points(
    monkeypatch: pytest.MonkeyPatch, position: tuple[float, float] | None,
) -> None:
    event = object() if position is not None else None

    def location(received: object) -> SimpleNamespace:
        assert received is event and position is not None
        return SimpleNamespace(x=position[0], y=position[1])

    monkeypatch.setitem(
        sys.modules, 'Quartz',
        SimpleNamespace(CGEventCreate=lambda _source: event, CGEventGetLocation=location),
    )
    assert macos_vhid.read_mac_cursor_position() == position


@pytest.mark.parametrize(('action', 'game_point', 'desktop'), [
    (PromptAction.ASSIST, ASSIST_POINT, (2270, 516)),
    (PromptAction.CHAIN_LEFT, CHAIN_LEFT, (-1477, -607)),
])
@pytest.mark.parametrize(('offset', 'accepted'), [
    pytest.param((-1 / 256, 0), True, id='live-left'),
    pytest.param((1 / 256, 0), True, id='right-quantum'),
    pytest.param((0, -1 / 256), True, id='up-quantum'),
    pytest.param((0, 1 / 256), True, id='down-quantum'),
    pytest.param((2 / 256, 0), False, id='beyond-quantum'),
    pytest.param((255 / 256, 0), False, id='real-right-movement'),
    pytest.param((-255 / 256, 0), False, id='real-left-movement'),
    pytest.param((0, 255 / 256), False, id='real-down-movement'),
    pytest.param((0, -255 / 256), False, id='real-up-movement'),
    pytest.param(None, False, id='unreadable'),
    pytest.param((0, float('nan')), False, id='invalid-y'),
])
def test_prompt_compares_raw_cursor_within_one_quantization_step(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, action: PromptAction,
    game_point: Point, desktop: tuple[int, int], offset: tuple[float, float] | None, accepted: bool,
) -> None:
    trace, pipe = replay
    captured_at = frame(trace, 2)
    tracker = trace.battle._playcover_prompts
    assert tracker.observe(PromptSample(
        captured_at, 0, ((action, PromptTarget(TEAM[1], game_point)),), WINDOW,
    ))
    raw_point = None if offset is None else (desktop[0] + offset[0], desktop[1] + offset[1])
    monkeypatch.setattr(trace.controller.game_win, 'game2win_pos', lambda _point: Point(*desktop))
    monkeypatch.setattr(pc_controller_base, 'read_mac_cursor_position', lambda: raw_point)

    assert prompt_run(trace, action).run_async().result(timeout=3)
    assert pipe.writes == (['click 1 100'] if accepted else [])
    assert tracker.consumed == accepted
    assert (tracker.pending is not None) == accepted
    if accepted:
        assert pipe.positions == [desktop]
        assert prompt_run(trace, action).run_async().result(timeout=3)
        assert pipe.writes == ['click 1 100']


class ObservedLock:
    def __init__(self) -> None:
        self.lock = Lock()
        self.waiting = Event()

    def acquire(self, blocking: bool = True) -> bool:
        if blocking and self.lock.locked():
            self.waiting.set()
        return self.lock.acquire(blocking=blocking)

    def release(self) -> None:
        self.lock.release()

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


@pytest.mark.parametrize(('action', 'point'), [
    (PromptAction.ASSIST, ASSIST_POINT), (PromptAction.CHAIN_RIGHT, CHAIN_RIGHT),
])
@pytest.mark.parametrize('change', [
    'none', 'cursor', 'unreadable', 'focus', 'window', 'cancel', 'stale_team', 'new_writer',
])
def test_prompt_rechecks_destination_after_team_lock_wait(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, action: PromptAction, point: Point, change: str,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    controller = trace.controller
    window = controller.game_win
    window.win_rect = WINDOW[2]
    window.get_win = lambda: SimpleNamespace(window_id=WINDOW[0], owner_pid=WINDOW[1])
    monkeypatch.setattr(zzz_pc_controller, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(controller, 'combat_prompt_viewport', type(controller).combat_prompt_viewport.__get__(controller))
    observed_at = frame(trace, 2)
    team = battle.agent_context.team_info
    tracker = battle._playcover_prompts
    team_lock = ObservedLock()
    monkeypatch.setattr(team, 'update_agent_lock', team_lock)
    clock = SimpleNamespace(now=observed_at + 0.4)
    monkeypatch.setattr(auto_battle_context, 'time', SimpleNamespace(time=lambda: clock.now))

    def offer(captured_at: float) -> None:
        assert tracker.observe(PromptSample(captured_at, 0, ((action, PromptTarget(TEAM[1], point)),), WINDOW))

    offer(observed_at + 0.3)
    run = prompt_run(trace, action)
    with monkeypatch.context() as patch:
        patch.setattr(pipe.mouse, 'nudge_cursor', team_lock.acquire)
        future = run.run_async()
        try:
            assert team_lock.waiting.wait(2)
            assert tracker.lock.locked() and pipe.mouse._lock.locked()
            if change == 'cursor':
                pc_controller_base.pyautogui.moveTo(70, 50)
            elif change == 'unreadable':
                def unreadable_cursor() -> Point:
                    raise OSError('unreadable cursor')

                patch.setattr(pc_controller_base.pyautogui, 'position', unreadable_cursor)
            elif change == 'focus':
                patch.setattr(window, 'is_win_active', False)
            elif change == 'window':
                patch.setattr(window, 'win_rect', Rect(101, 100, 1272, 689))
            elif change == 'cancel':
                run.stop()
            elif change == 'stale_team':
                clock.now = observed_at + 0.81
            elif change == 'new_writer':
                position = pc_controller_base.pyautogui.position

                def cursor_during_publication() -> Point:
                    assert not tracker.lock.locked()
                    assert team_lock.acquire(blocking=False)
                    return position()

                patch.setattr(pc_controller_base.pyautogui, 'position', cursor_during_publication)
        finally:
            if team_lock.lock.locked():
                team_lock.release()
        try:
            future.result(timeout=3)
        finally:
            if change == 'new_writer' and team_lock.lock.locked():
                team_lock.release()

    if change != 'none':
        assert pipe.writes == []
        assert tracker.pending is None and not tracker.consumed
        assert team.last_touch_at == battle.state_record_service.last_touch_at == -1
        clock.now = observed_at + 1
        names = TEAM[2:] + TEAM[:2]
        assert team.update_agent_list([(AGENTS[name], None) for name in names], [0] * 3, [0] * 3, [0] * 3, clock.now)
        offer(clock.now)
        assert prompt_run(trace, action).run_async().result(timeout=3)

    assert tracker.pending is not None and tracker.consumed
    assert prompt_run(trace, action).run_async().result(timeout=3)
    assert pipe.writes == ['click 1 100']
    assert pipe.positions == [point.tuple()]


@pytest.mark.parametrize('change', ['target', 'coordinates', 'expired'])
def test_assist_rejects_an_ineligible_latest_offer_after_waiting_for_hid(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    trace, pipe = replay
    captured_at = frame(trace, 2)
    tracker = trace.battle._playcover_prompts
    assert tracker.observe(PromptSample(
        captured_at, 0, ((PromptAction.ASSIST, PromptTarget(TEAM[1], ASSIST_POINT)),), WINDOW,
    ))
    clock = SimpleNamespace(now=captured_at + 0.1)
    monkeypatch.setattr(auto_battle_context, 'time', SimpleNamespace(time=lambda: clock.now))
    entered = pipe.block_command(monkeypatch)
    with pipe.mouse._lock:
        result = prompt_run(trace).run_async()
        assert entered.wait(2)
        if change == 'expired':
            clock.now = captured_at + 0.651
        else:
            target = (
                PromptTarget(TEAM[0], ASSIST_POINT) if change == 'target'
                else PromptTarget(TEAM[1], Point(ASSIST_POINT.x + 5, ASSIST_POINT.y))
            )
            assert tracker.observe(PromptSample(captured_at + 0.05, 0, ((PromptAction.ASSIST, target),), WINDOW))
    result.result(timeout=3)
    assert pipe.writes == []
    assert not tracker.consumed and tracker.pending is None


@pytest.mark.parametrize(('action', 'key'), [(PromptAction.ASSIST, 'c'), (PromptAction.CHAIN_LEFT, 'q')])
@pytest.mark.parametrize('change', ['same', 'replaced', 'cleared'])
def test_named_native_prompt_checks_active_target_after_delay(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, action: PromptAction, key: str, change: str,
) -> None:
    trace, pipe = replay
    trace.battle.ctx.is_playcover_touch_ui = False
    trace.controller.touch_ui_enabled = False
    frame(trace, 2)
    state = f'{action.observation_prefix}-{TEAM[1]}'
    service = trace.battle.state_record_service
    trace.observe(state)
    entered, resume = Event(), Event()

    def pause(_seconds: float) -> None:
        entered.set()
        assert resume.wait(2)

    monkeypatch.setattr(btn_quick_assist, 'time', SimpleNamespace(sleep=pause))
    atom = trace.battle.atomic_op_factory.get_atomic_op(OperationDef(
        {'op_name': action.value, 'prompt_agent': TEAM[1], 'pre_delay': .1},
    ))
    result = OperationExecutor([atom], time.time()).run_async()
    try:
        assert entered.wait(2)
        if change == 'replaced':
            trace.observe(f'{action.observation_prefix}-{TEAM[0]}')
            assert service.get_state_recorder(state).last_record_time == 0
            assert not service.latest_trace_record(state).is_clear
        elif change == 'cleared':
            service.update_state(StateRecord(state, time.time(), is_clear=True))
    finally:
        resume.set()
    result.result(timeout=3)
    assert trace.events == ([f'key {key}'] if change == 'same' else [])
    assert pipe.writes == []


@pytest.mark.parametrize('ack', ['OK', 'timeout'])
def test_assist_consumes_offer_and_waits_for_post_input_hud(
    replay: tuple[Trace, Pipe], ack: str,
) -> None:
    trace, pipe = replay
    started = frame(trace, 2)
    observe_assist(trace)
    pipe.response = ack
    assert prompt_run(trace).run_async().result(timeout=3)
    team = trace.battle.agent_context.team_info
    tracker = trace.battle._playcover_prompts
    assert pipe.writes == ['click 1 100']
    assert pipe.positions == [ASSIST_POINT.tuple()]
    assert team.last_touch_at > started
    assert trace.battle.playcover_prompt_pending(time.time())
    assert tracker.confirm(TEAM[1], started) is None
    assert tracker.confirm(TEAM[0], time.time()) is None
    assert prompt_run(trace).run_async().result(timeout=3)
    assert pipe.writes == ['click 1 100']

    confirmed = frame(trace, 1)
    trace.battle.confirm_playcover_prompt(TEAM[1], confirmed)
    assert not trace.battle.playcover_prompt_pending(confirmed)
    assert trace.battle.state_record_service.get_state_recorder(f'前台-{TEAM[1]}').last_record_time == confirmed

    frame(trace, 2)
    observe_assist(trace)
    assert prompt_run(trace).run_async().result(timeout=3)
    assert len(pipe.writes) == 1
    tracker.observe(PromptSample(tracker.sample.captured_at + .001, 0))
    tracker.observe(PromptSample(tracker.sample.captured_at + .2, 0))
    # Two demonstrably absent frames end the old offer. A session restart
    # cannot reuse a frame from before its own start time.
    assert tracker.consumed is False


@pytest.mark.parametrize('phoenix_side', ['left', 'right'])
def test_chain_chooses_offered_side_from_the_live_rule(
    replay: tuple[Trace, Pipe], phoenix_side: str, templates: TemplateLoader,
) -> None:
    trace, pipe = replay
    name = 'Prompt replay'
    data = {
        'team_list': [TEAM],
        'scenes': [
            {'handlers': [{'states': '', 'operations': [{'op_name': '等待秒数', 'seconds': .1}]}]},
            _chain_scene(),
        ],
    }
    validate_touch_preset(data)
    assert save_new(name, data) == name
    op = AutoBattleOperator(trace.battle, 'auto_battle', name)
    trace.battle.auto_op = op
    op.init()
    try:
        trace.battle.ctx.template_loader = templates
        frame(trace, 2)
        left, right = ('phoenix', 'remielle') if phoenix_side == 'left' else ('remielle', 'phoenix')
        screen = chain_screen(templates, left, right)
        trace.battle._observe_playcover_prompts(screen, time.time(), in_battle=False)
        assert op.trigger_2_scene[CHAIN].match_execution(time.time()) is None
        screen[869:886, 835:1085] = (211, 106, 42)
        trace.battle._observe_playcover_prompts(screen, time.time(), in_battle=False)
        assert match(op, f'on {phoenix_side}', CHAIN).run_async().result(timeout=3)
        assert pipe.positions == [(CHAIN_LEFT if phoenix_side == 'left' else CHAIN_RIGHT).tuple()]
    finally:
        op.dispose()


@pytest.mark.parametrize(('width', 'height', 'rgb', 'available'), [
    pytest.param(0, 17, (211, 106, 42), False, id='missing'),
    pytest.param(249, 17, (211, 106, 42), False, id='too-late'),
    pytest.param(250, 17, (211, 106, 42), True, id='minimum-fill'),
    pytest.param(285, 1, (211, 106, 42), False, id='colored-line'),
    pytest.param(285, 17, (211, 170, 142), False, id='wrong-color'),
])
def test_playcover_chain_time_requires_enough_orange_fill(
    width: int, height: int, rgb: tuple[int, int, int], available: bool,
) -> None:
    screen = np.zeros((1080, 1920, 3), dtype=np.uint8)
    x = 960 - width // 2
    screen[869:869 + height, x:x + width] = rgb
    assert playcover_chain_time_available(screen) is available


def test_masked_portraits_and_ready_rim_distinguish_mobile_prompts(
    templates: TemplateLoader,
) -> None:
    assert not recognize_playcover_assist(assist_screen(templates, lit=False), templates, CANDIDATES)
    screen = assist_screen(templates)
    offers = dict(recognize_playcover_assist(screen, templates, CANDIDATES))
    assert offers[PromptAction.ASSIST].name == TEAM[1]
    assert offers[PromptAction.ASSIST].point.tuple() == ASSIST_POINT.tuple()
    assert not recognize_playcover_chain(screen, templates, CANDIDATES)
    duplicate = chain_screen(templates, 'phoenix', 'phoenix')
    assert not recognize_playcover_chain(duplicate, templates, CANDIDATES)
    choices = chain_screen(templates, 'remielle', 'phoenix')
    chain = dict(recognize_playcover_chain(choices, templates, CANDIDATES))
    assert chain[PromptAction.CHAIN_LEFT].name == TEAM[0]
    assert chain[PromptAction.CHAIN_RIGHT].name == TEAM[1]
    assert chain[PromptAction.CHAIN_RIGHT].point.tuple() == CHAIN_RIGHT.tuple()


def test_chain_scoring_waits_for_every_left_template_and_joins_on_error(
    templates: TemplateLoader, monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = chain_screen(templates, 'velina', 'phoenix')
    score = playcover_prompts._score_portrait
    started, finish = Event(), Event()

    def fail_one(crop: np.ndarray, template: tuple[int, np.ndarray, np.ndarray]) -> object:
        if template[0] == 0:
            started.set()
            assert finish.wait(3)
            raise RuntimeError('scoring failed')
        return score(crop, template)

    monkeypatch.setattr(playcover_prompts, '_score_portrait', fail_one)
    details = {}
    with ThreadPoolExecutor(max_workers=1) as caller:
        result = caller.submit(recognize_playcover_chain, screen, templates, CANDIDATES, trace=details)
        try:
            assert started.wait(3)
            assert not result.done()
            assert details['chain_cards']['right'] == {'result': 'skipped'}
        finally:
            finish.set()
        with pytest.raises(RuntimeError, match='scoring failed'):
            result.result(timeout=3)
    assert not any(worker.name.startswith('od_playcover_chain') for worker in threads())


@pytest.mark.parametrize('trace_enabled', [False, True])
def test_stop_during_chain_scoring_joins_workers_without_dispatch(
    replay: tuple[Trace, Pipe], templates: TemplateLoader, automatic: AutoBattleOperator,
    monkeypatch: pytest.MonkeyPatch, trace_enabled: bool,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    battle.ctx.template_loader = templates
    battle.last_check_in_battle = False
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', str(int(trace_enabled)))
    monkeypatch.setattr(battle, 'stop_context', lambda: None)
    start = frame(trace)
    screen = chain_screen(templates, 'velina', 'phoenix')
    screen[869:886, 813:1080] = (211, 106, 42)
    score = playcover_prompts._score_portrait
    workers = set()
    workers_lock = Lock()
    started, finish = Event(), Event()

    def block(crop: np.ndarray, template: tuple[int, np.ndarray, np.ndarray]) -> object:
        with workers_lock:
            workers.add(current_thread().name)
            if len(workers) == playcover_prompts._CHAIN_MATCH_WORKERS:
                started.set()
        assert finish.wait(3)
        return score(crop, template)

    monkeypatch.setattr(playcover_prompts, '_score_portrait', block)
    assert automatic.start_running_async()
    with ThreadPoolExecutor(max_workers=1) as caller:
        result = caller.submit(battle._observe_playcover_prompts, screen, start + 0.1, in_battle=False)
        try:
            assert started.wait(3)
            battle.stop_auto_battle()
            assert not automatic.is_running
        finally:
            finish.set()
        result.result(timeout=3)
    assert len(workers) == playcover_prompts._CHAIN_MATCH_WORKERS
    assert not any(worker.name in workers for worker in threads())
    tracker = battle._playcover_prompts
    assert not pipe.writes and not tracker.consumed and tracker.pending is None


@pytest.fixture(params=[False, True], ids=['source', 'merged'])
def automatic(replay: tuple[Trace, Pipe], request: pytest.FixtureRequest) -> AutoBattleOperator:
    if not GUIDE.is_file():
        pytest.skip('The verified player Guide is local.')
    source = GUIDE.read_bytes()
    assert hashlib.sha256(source).hexdigest() == GUIDE_SHA256
    preset = derive_automatic_rotation(yaml.safe_load(source))
    validate_touch_preset(preset)
    assert save_new(PRESET_NAME, preset) == PRESET_NAME
    battle = replay[0].battle
    battle.last_check_in_battle = True
    operator = AutoBattleOperator(battle, 'auto_battle', PRESET_NAME, read_from_merged=request.param)
    battle.auto_op = operator
    operator.init()
    request.addfinalizer(operator.dispose)
    return operator


@pytest.mark.parametrize('trace_enabled', [False, True])
@pytest.mark.parametrize(('case', 'outcome', 'writes'), [
    ('ok', 'acknowledged', 1),
    ('helper_error', 'helper_error', 1),
    ('lost_ack', 'ack_timeout', 1),
    ('write_error', 'write_failed', 0),
    ('no_stdin', 'prewrite_rejected', 0),
    ('bad_position', 'prewrite_rejected', 0),
    ('held', 'prewrite_rejected', 0),
    ('stop', 'prewrite_rejected', 0),
    ('observation_replaced', 'acknowledged', 1),
])
def test_velina_ex_match_and_click_evidence(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, trace_enabled: bool, case: str, outcome: str, writes: int,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    context, service = battle.agent_context, battle.state_record_service
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1' if trace_enabled else '0')
    now = time.time()

    def observe(slot: int, stamp: float, windbloom: int, *, display: bool = False) -> None:
        agents = [(AGENTS[name], None) for name in TEAM[slot:] + TEAM[:slot]]
        assert context.team_info.update_agent_list(agents, [0] * 3, [1, 0, 0], [0] * 3, stamp)
        readings = context._get_agent_state_records(stamp) + [StateRecord('维琳娜-风华', stamp, windbloom)]
        service.batch_update_states(readings)
        if display:
            context._record_trace_hud(agents, readings, stamp, None)

    observe(1, now - 1.703, 0, display=trace_enabled)
    captured_at = now - .207
    observe(2, captured_at, 0)
    if case == 'observation_replaced':
        original_match = conditional_operator.ConditionalOperator._match_scene

        def replace_after_match(
            operator: AutoBattleOperator, scene: Scene, stamp: float,
        ) -> tuple[ExecutionInfo | None, bool]:
            result = original_match(operator, scene, stamp)
            if result[0] is not None:
                observe(2, now - .05, 46)
            return result

        monkeypatch.setattr(conditional_operator.ConditionalOperator, '_match_scene', replace_after_match)

    if case == 'helper_error':
        pipe.response = 'ERROR injected rejection'
    elif case == 'lost_ack':
        pipe.response = 'timeout'
    elif case == 'write_error':
        def reject_write(line: str) -> None:
            raise BrokenPipeError('injected write error')

        monkeypatch.setattr(pipe, 'write', reject_write)
    elif case == 'no_stdin':
        pipe.mouse._process.stdin = None
    elif case == 'bad_position':
        monkeypatch.setattr(trace.controller.game_win, 'game2win_pos', lambda _: None)
    elif case == 'held':
        monkeypatch.setattr(trace.controller, '_touch_held', True)

    # Fix only the display clock so the two observation ages are reproducible.
    monkeypatch.setattr(auto_battle_operator, 'time', SimpleNamespace(time=lambda: now))
    entered = pipe.block_command(monkeypatch) if case == 'stop' else None
    with automatic._task_lock:
        info, stable_miss = automatic._match_scene(automatic.normal_scene, now)
        assert info is not None and not stable_miss and 'Build first Windbloom stage' in info.expr_display
        if entered is not None:
            pipe.mouse._lock.acquire()
        execution = automatic._start_task(info, id(automatic.normal_scene), now)
    if entered is not None:
        try:
            assert entered.wait(2)
            worker = automatic.running_executor._worker
            automatic.stop_running()
        finally:
            pipe.mouse._lock.release()
        worker.result(timeout=3)
    assert execution.result(timeout=3) is (case != 'stop')
    assert pipe.writes == ['click 1 100'] * writes
    attack = service.get_state_recorder('按键-特殊攻击')
    assert (attack.last_record_time > 0) is (outcome == 'acknowledged')
    assert service.get_state_recorder('自定义-First EX attempted').last_record_time > 0
    if case != 'observation_replaced':
        observe(2, time.time(), 0)
        assert automatic.normal_scene.match_execution(time.time()) is None
    assert not battle._playcover_prompts.consumed and battle._playcover_prompts.pending is None

    messages = [message for message in caplog.messages if message.startswith('PlayCover trace ')]
    if not trace_enabled:
        assert messages == []
        return
    rule, = (message for message in messages if message.startswith('PlayCover trace rule_matched '))
    assert f"display_hud={{'captured_at': {now - 1.703}, 'age_ms': 1703, 'front': 'phoenix'" in rule
    if case == 'observation_replaced':
        assert "match_observation={'status': 'unverified'" in rule
        assert "'age_ms': 207" not in rule
    else:
        assert "match_observation={'status': 'verified', 'version': 2" in rule
        for name, value in (('front', "'velina'"), ('windbloom', '0'), ('special', 'True')):
            assert f"'{name}': {{'value': {value}, 'captured_at': {captured_at}, 'age_ms': 207}}" in rule
    request, = (message for message in messages if message.startswith('PlayCover trace input_request '))
    result, = (message for message in messages if message.startswith('PlayCover trace special_tap_result '))
    assert request.split()[3] == result.split()[3]
    assert f"outcome='{outcome}'" in result
    assert ('write_attempted_at=None' in result) is (outcome == 'prewrite_rejected')
    assert ('written_at=None' in result) is (not writes)
    assert ('reply_at=None' in result) is (outcome not in ('acknowledged', 'helper_error'))
    if case == 'stop':
        assert any('input_cancelled' in message and request.split()[3] in message for message in messages)


@pytest.mark.parametrize(('gap', 'offer_age'), [(0.157534, 0.324884), (0.190758, 0.354581)])
@pytest.mark.parametrize('case', [
    'fresh', 'no_fan', 'missing_team', 'wrong_order', 'missing_gauge', 'missing_gauge_fresh_prior',
    'busy', 'no_offer', 'irrelevant', 'replaced', 'window_changed', 'stopped', 'stopped_in_queue',
    'late_rule', 'expired_during_read',
])
def test_assist_refresh_uses_the_offer_frame_before_publishing(
    replay: tuple[Trace, Pipe], templates: TemplateLoader, automatic: AutoBattleOperator,
    monkeypatch: pytest.MonkeyPatch, gap: float, offer_age: float, case: str,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    battle.ctx.template_loader = templates
    battle.last_check_in_battle = False  # Isolate the prompt branch from the normal rotation.
    agent = battle.agent_context
    agent.init_auto_op(automatic)
    assert agent._check_agent_interval == 0.2
    service = battle.state_record_service
    tracker = battle._playcover_prompts
    team_at = time.time()
    offer_at = team_at + gap
    clock = SimpleNamespace(now=offer_at + (0.2 if case == 'missing_gauge_fresh_prior' else offer_age))
    wall_time = SimpleNamespace(
        time=lambda: clock.now, monotonic=time.monotonic, sleep=time.sleep,
        perf_counter=time.perf_counter, perf_counter_ns=time.perf_counter_ns,
    )
    for module in (auto_battle_context, conditional_operator, macos_vhid):
        monkeypatch.setattr(module, 'time', wall_time)
    wake = Event()
    triggered = automatic._trigger_scene

    def observe_trigger(name: str, token: _QueuedTrigger) -> None:
        try:
            triggered(name, token)
        finally:
            if name == ASSIST:
                wake.set()

    monkeypatch.setattr(automatic, '_trigger_scene', observe_trigger)
    empty = assist_screen(templates, lit=False)
    offer = assist_screen(templates)
    order = TEAM[2:] + TEAM[:2]
    wind = '维琳娜-风华'
    reads = []

    def portraits(screen: np.ndarray) -> list[tuple[object, None]]:
        if screen is offer and case == 'missing_team':
            return [(AGENTS[name], None) for name in order[:2]]
        if screen is offer and case == 'wrong_order':
            return [(AGENTS[name], None) for name in (order[0], order[2], order[1])]
        return [(AGENTS[name], None) for name in order]

    def gauges(screen: np.ndarray, captured_at: float, *_: object) -> tuple[list, list, list, list[StateRecord]]:
        reads.append(captured_at)
        if screen is offer:
            if case in ('missing_gauge', 'missing_gauge_fresh_prior'):
                return [], [], [], []
            if case == 'replaced':
                battle._observe_playcover_prompts(empty, offer_at + 0.01, in_battle=True)
            elif case == 'window_changed':
                monkeypatch.setattr(trace.controller, 'combat_prompt_viewport', lambda *_: (42, 99, WINDOW[2]))
            elif case == 'stopped':
                monkeypatch.setattr(battle, 'stop_context', lambda: None)
                battle.stop_auto_battle()
            elif case == 'expired_during_read':
                clock.now = offer_at + 0.651
        return [], [], [], [StateRecord(wind, captured_at, 0)]

    monkeypatch.setattr(agent, '_check_agent_in_parallel', portraits)
    monkeypatch.setattr(agent, '_check_all_agent_state', gauges)
    assert automatic.start_running_async()
    if case != 'no_fan':
        service.update_state(StateRecord('自定义-Fan input returned', team_at))
    battle._check_playcover_agent_and_assist(empty, team_at)
    assert agent.team_info.observed_at == team_at
    assert offer_at + offer_age - team_at > 0.45
    generation = battle._stop_generation
    if case == 'stopped_in_queue':
        monkeypatch.setattr(battle, 'stop_context', lambda: None)
        battle.stop_auto_battle()
    if case == 'irrelevant':
        del automatic.trigger_2_scene[ASSIST]
    if case == 'late_rule':
        clock.now = offer_at + 0.451
    if case == 'busy':
        agent._check_agent_lock.acquire()
    try:
        battle._check_playcover_agent_and_assist(empty if case == 'no_offer' else offer, offer_at, generation)
    finally:
        if case == 'busy':
            agent._check_agent_lock.release()

    if case in ('fresh', 'no_fan', 'late_rule'):
        assert wake.wait(2)
        deadline = time.monotonic() + 2
        while automatic._task_future is not None and time.monotonic() < deadline:
            time.sleep(0.002)
        assert automatic._task_future is None
        assert reads == [team_at, offer_at]
        if case != 'fresh':
            assert agent._last_check_agent_time == team_at
        assert service.latest_trace_record(wind).trigger_time == offer_at
        assert service.latest_trace_record(ASSIST).trigger_time == offer_at
    elif case != 'stopped':
        current = service.latest_trace_record(ASSIST)
        assert current is None or current.is_clear
    if case in ('busy', 'no_offer', 'wrong_order', 'missing_team', 'irrelevant', 'stopped_in_queue'):
        assert reads == [team_at]
    if case == 'replaced':
        assert tracker.sample.captured_at == offer_at + 0.01
        assert agent.team_info.observed_at == team_at
    if case == 'fresh':
        assert pipe.writes == ['click 1 100']
        assert (tracker.pending[0], tracker.consumed) == (TEAM[1], True)
        battle._check_playcover_agent_and_assist(offer, offer_at)
        assert reads == [team_at, offer_at]
        assert pipe.writes == ['click 1 100']
    else:
        assert pipe.writes == []
        assert tracker.pending is None and not tracker.consumed


@pytest.mark.parametrize('assist', [False, True], ids=['post-fan-next', 'entry-assist'])
def test_automatic_requires_fresh_remielle_entry_stock(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, assist: bool,
) -> None:
    trace, _ = replay
    service = trace.battle.state_record_service
    if assist:
        trace.observe('自定义-Phoenix revisited')
    else:
        now = time.time() - 4
        service.batch_update_states([
            StateRecord(f'自定义-{flag}', now) for flag in ('First fan attempted', 'Fan input returned')
        ])
    samples = [
        (3, 1, 0, True), (3, 50, 0, True), (3, 74, 0, True), (3, 0, 0, True), (1, 0, 0, True),
        (3, 75, 0, False), (0, 0, 0, False), (2, 50, 0, False), (None, 50, 0, False),
        (3, None, 0, False), (3, 50, .5, False), (3, 0, .5, False),
    ]
    scene = automatic.trigger_2_scene[ASSIST] if assist else automatic.normal_scene
    expected_rule = 'Accept a stocked Remielle entry assist' if assist else 'Recover via eligible Remielle'
    for stock, radiance, age, allowed in samples:
        capture = frame(trace, 2)
        service.batch_update_states([
            StateRecord('维琳娜-风华', capture, 0),
            StateRecord('蕾米埃尔-虚曜', capture - age, stock, is_clear=stock is None),
            StateRecord('蕾米埃尔-浮晖', capture - age, radiance, is_clear=radiance is None),
        ])
        if assist:
            trace.observe(ASSIST)
            trace.observe(f'快速支援-{TEAM[0]}')
        matched, _ = automatic._match_scene(scene, time.time())
        if allowed:
            assert matched and expected_rule in matched.expr_display, (stock, radiance, age)
        else:
            assert matched is None, (stock, radiance, age)


def test_automatic_retries_interrupted_shift_after_chain_expires(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    service = battle.state_record_service

    def observe_shift_gauges() -> None:
        captured_at = frame(trace)
        service.batch_update_states([
            StateRecord('蕾米埃尔-虚曜', captured_at, 0), StateRecord('蕾米埃尔-浮晖', captured_at, 97),
        ])

    observe_shift_gauges()
    service.update_state(StateRecord('自定义-Empty pips', time.time() - 0.6))
    started = Event()
    pipe.on_ack = started.set
    shift = match(automatic, 'Shift after refill')
    result = shift.run_async()
    try:
        assert started.wait(2)
    finally:
        shift.stop()
    assert not result.result(timeout=3)
    assert pipe.writes == ['press 1 0', 'release 1 0']
    assert service.get_state_recorder('自定义-Shift input returned').last_record_time <= 0

    service.update_state(StateRecord('自定义-Shift attempted', trigger_time_add=2.1))
    battle.last_check_in_battle = False
    assert automatic._match_scene(automatic.normal_scene, time.time()) == (None, False)
    battle.last_check_in_battle = True
    observe_shift_gauges()
    assert match(automatic, 'Retry one interrupted Shift').run_async().result(timeout=5)
    assert pipe.writes == ['press 1 0', 'release 1 0'] * 2
    observe_shift_gauges()
    assert match(automatic, 'Request Phoenix').run_async().result(timeout=3)
    assert pipe.writes == ['press 1 0', 'release 1 0'] * 2 + ['click 1 100']


def test_automatic_builds_velina_energy_when_missed_assist_leaves_no_entry_stock(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service
    captured_at = frame(trace, 2)
    service.batch_update_states([
        StateRecord('维琳娜-风华', captured_at, 0), StateRecord('蕾米埃尔-虚曜', captured_at, 0),
        StateRecord('蕾米埃尔-浮晖', captured_at, 56), StateRecord('维琳娜-特殊技可用', captured_at, is_clear=True),
        *(StateRecord(f'自定义-{flag}', captured_at - 4) for flag in (
            'First fan attempted', 'Fan attempted', 'Fan input returned', 'Second EX attempted',
        )),
    ])
    assert match(automatic, 'Rearm Velina after a missed reverse assist').run_async().result(timeout=3)
    assert pipe.writes == []
    assert match(automatic, 'Build Velina energy').run_async().result(timeout=3)
    assert pipe.positions == [trace.controller.TOUCH_NORMAL_ATTACK.tuple()]

    captured_at = frame(trace, 2)
    service.update_state(StateRecord('维琳娜-风华', captured_at, 0))
    trace.observe('维琳娜-特殊技可用')
    assert match(automatic, 'Build first Windbloom stage').run_async().result(timeout=3)
    assert pipe.positions[-1] == trace.controller.TOUCH_BUTTON_POS['special_attack'].tuple()


@pytest.mark.parametrize('trace_enabled', [False, True])
@pytest.mark.parametrize('case', [
    'fresh', 'no_chain', 'old_chain', 'submitted_chain', 'missing_gauge', 'stale_hud', 'wrong_order',
    'active_assist', 'stopped', 'late_team', 'new_chain', 'stale_at_write', 'superseded_before_start', 'denied', 'lost_ack',
])
def test_automatic_recovers_once_from_a_missed_chain_after_shift(
    replay: tuple[Trace, Pipe], templates: TemplateLoader, automatic: AutoBattleOperator,
    monkeypatch: pytest.MonkeyPatch, case: str, trace_enabled: bool,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    battle.ctx.template_loader = templates
    agent = battle.agent_context
    agent.init_auto_op(automatic)
    service = battle.state_record_service
    tracker = battle._playcover_prompts
    clock = SimpleNamespace(now=0.0)
    wall_time = SimpleNamespace(time=lambda: clock.now)
    monkeypatch.setattr(auto_battle_context, 'time', wall_time)
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', str(int(trace_enabled)))
    waits = []
    monkeypatch.setattr(btn_common, 'time', SimpleNamespace(sleep=waits.append))
    base = time.time()
    captured_at = base + 2.231842
    now = base + 2.568639
    gauge = '蕾米埃尔-浮晖'
    attempted = Battle.PLAYCOVER_MISSED_CHAIN_NEXT_ATTEMPT.value

    lineup = TEAM
    radiance = 97

    def portraits(_screen: np.ndarray) -> list[tuple[object, None]]:
        return [(AGENTS[name], None) for name in lineup]

    def readings(_screen: np.ndarray, stamp: float, *_: object) -> tuple[list, list, list, list[StateRecord]]:
        return [], [], [], [
            StateRecord('蕾米埃尔-虚曜', stamp, 0),
            StateRecord(gauge, stamp, radiance, is_clear=case == 'missing_gauge' and stamp == captured_at),
        ]

    monkeypatch.setattr(agent, '_check_agent_in_parallel', portraits)
    monkeypatch.setattr(agent, '_check_all_agent_state', readings)
    empty = np.zeros((1080, 1920, 3), dtype=np.uint8)
    offered = chain_screen(templates, 'velina', 'phoenix')
    offered[869:886, 813:1082] = (211, 106, 42)
    clock.now = base - .4
    battle._check_playcover_agent_and_assist(empty, base - .61)
    assert agent.team_info.observed_at == base - .61
    if case != 'no_chain':
        stamp = base - .6 if case == 'old_chain' else base + 1.204339
        clock.now = stamp + .22
        battle.last_check_in_battle = False
        battle._observe_playcover_prompts(offered, stamp, in_battle=False)
        assert tracker.last_chain_offer_at == stamp
        if case == 'submitted_chain':
            tracker.chain_input_attempted = True
        battle._observe_playcover_prompts(empty, stamp + .15, in_battle=False)
    service.batch_update_states([
        StateRecord('自定义-Shift attempted', base - 1.7931578),
        StateRecord('自定义-Shift input returned', base + .5082161),
    ])
    clock.now = captured_at + (.451 if case == 'stale_hud' else .315229)
    battle.last_check_in_battle = True
    if case == 'wrong_order':
        lineup = [TEAM[0], TEAM[2], TEAM[1]]
    battle._check_playcover_agent_and_assist(assist_screen(templates) if case == 'active_assist' else empty, captured_at)
    assert agent.team_info.observed_at == captured_at
    clock.now = max(now, clock.now)
    info, _ = automatic._match_scene(automatic.normal_scene, clock.now)
    denied_at_match = {'no_chain', 'old_chain', 'submitted_chain', 'missing_gauge', 'stale_hud', 'wrong_order', 'active_assist'}
    if case in denied_at_match:
        assert info is None or 'Recover one Phoenix handoff' not in info.expr_display
        assert not pipe.writes
        assert service.get_state_recorder(attempted).last_record_time <= 0
        return

    assert info is not None and 'Recover one Phoenix handoff' in info.expr_display
    assert tracker.missed_chain_hud_at == captured_at
    guard_cases = {'stopped', 'late_team', 'new_chain', 'stale_at_write', 'superseded_before_start'}
    run = OperationExecutor(info.op_list, clock.now)
    if case in guard_cases:
        if case == 'superseded_before_start':
            radiance = 80
            newer_hud = captured_at + .25
            battle._check_playcover_agent_and_assist(empty, newer_hud)
            assert tracker.missed_chain_hud_at == newer_hud
            future = run.run_async()
            radiance = 97
        else:
            entered = pipe.block_command(monkeypatch)
            with pipe.mouse._lock:
                future = run.run_async()
                assert entered.wait(2)
                if case == 'stopped':
                    assert not run.stop()
                elif case == 'late_team':
                    lineup = [TEAM[0], TEAM[2], TEAM[1]]
                    battle._check_playcover_agent_and_assist(empty, captured_at + .25)
                elif case == 'new_chain':
                    battle.last_check_in_battle = False
                    battle._observe_playcover_prompts(offered, captured_at + .25, in_battle=False)
                else:
                    clock.now = captured_at + .451
        assert not future.result(3)
        assert not pipe.writes
        assert not waits
        assert service.get_state_recorder(attempted).last_record_time <= 0
        assert service.get_state_recorder('自定义-Phoenix requested').last_record_time <= 0
        assert service.get_state_recorder('自定义-Phoenix handoff retried').last_record_time <= 0
        lineup = TEAM
        clock.now = base + 3.05
        battle.last_check_in_battle = True
        new_hud = clock.now - .25
        battle._check_playcover_agent_and_assist(empty, new_hud)
        fresh, _ = automatic._match_scene(automatic.normal_scene, clock.now)
        assert fresh is not None and 'Recover one Phoenix handoff' in fresh.expr_display
        assert OperationExecutor(fresh.op_list, clock.now).run_async().result(3)
        assert pipe.writes == ['click 1 100']
    else:
        if case == 'denied':
            pipe.response = 'ERROR locked'
        elif case == 'lost_ack':
            pipe.response = 'timeout'
        assert run.run_async().result(3) is (case == 'fresh')
        assert pipe.writes == ['click 1 100']
        assert pipe.positions == [trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()]
        assert (service.get_state_recorder(Battle.BTN_SWITCH_NEXT.value).last_record_time > 0) is (case == 'fresh')
        assert tracker.missed_chain_hud_at is None
    assert service.get_state_recorder(attempted).last_record_time > 0
    assert waits == ([] if case in ('denied', 'lost_ack') else [0.8])

    # Even a subsequent selector and good HUD cannot duplicate an attempt
    # once the device may have received the command.
    lineup = TEAM
    clock.now = base + 3.25
    battle.last_check_in_battle = False
    battle._observe_playcover_prompts(offered, clock.now - .05, in_battle=False)
    clock.now = base + 3.7
    battle.last_check_in_battle = True
    battle._check_playcover_agent_and_assist(empty, clock.now - .25)
    assert automatic._match_scene(automatic.normal_scene, clock.now)[0] is None

    # No late Shift restart or second Next, even with another fresh matching HUD.
    lineup = TEAM
    clock.now = base + 6
    battle.last_check_in_battle = True
    battle._check_playcover_agent_and_assist(empty, clock.now - .25)
    assert automatic._match_scene(automatic.normal_scene, clock.now)[0] is None
    assert pipe.writes == ['click 1 100']


@pytest.mark.parametrize('release_rejected', [False, True])
def test_fan_marks_return_after_release_and_before_settle(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, monkeypatch: pytest.MonkeyPatch,
    release_rejected: bool,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service
    service.update_state(StateRecord('维琳娜-风华', frame(trace, 2), 90))
    returned = service.get_state_recorder('自定义-Fan input returned')
    settled: list[float] = []

    def mark_settle(wait: AtomicWait) -> None:
        assert pipe.writes == ['press 1 0', 'release 1 0']
        assert returned.last_record_time > 0
        settled.append(wait.wait_seconds)

    def after_press() -> None:
        assert returned.last_record_time <= 0
        if release_rejected:
            pipe.on_ack = lambda: setattr(pipe, 'response', 'ERROR release denied')

    pipe.on_ack = after_press
    monkeypatch.setattr(AtomicWait, 'execute', mark_settle)
    future = match(automatic, 'Eye of the Storm').run_async()
    if release_rejected:
        with pytest.raises(RuntimeError, match='release denied'):
            future.result(timeout=5)
        assert returned.last_record_time <= 0
        assert settled == []
    else:
        assert future.result(timeout=5)
        assert settled == [0.8]


@pytest.mark.parametrize('denied', [False, True], ids=['missing_position', 'denied_press'])
def test_failed_fan_does_not_admit_reverse_assist(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, monkeypatch: pytest.MonkeyPatch,
    denied: bool,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service
    service.update_state(StateRecord('维琳娜-风华', frame(trace, 2), 90))
    with monkeypatch.context() as patch:
        if denied:
            pipe.response = 'ERROR denied'
        else:
            patch.setattr(trace.controller.game_win, 'game2win_pos', lambda _pos: None)
        assert match(automatic, 'Eye of the Storm').run_async().result(timeout=3) is False
    pipe.response = 'OK'
    assert not trace.controller._touch_held
    assert pipe.writes == (['press 1 0'] if denied else [])
    assert service.get_state_recorder('自定义-Fan input returned').last_record_time <= 0
    assert service.get_state_recorder(Battle.BTN_SWITCH_NORMAL_ATTACK.value + '-按下').last_record_time <= 0
    service.update_state(StateRecord('维琳娜-风华', frame(trace, 2), 0))
    observe_assist(trace)
    trace.observe(ASSIST)
    trace.observe(f'快速支援-{TEAM[1]}')
    assert automatic.trigger_2_scene[ASSIST].match_execution(time.time()) is None


@pytest.mark.parametrize('wrapped', [False, True], ids=['plain', 'guarded'])
def test_failed_special_skips_suffix_but_a_fresh_hold_completes(
    replay: tuple[Trace, Pipe], wrapped: bool,
) -> None:
    trace, pipe = replay
    action = {'op_name': Battle.BTN_SWITCH_SPECIAL_ATTACK.value, 'way': '按下', 'press': 0.01}
    marker = '自定义-Shift input returned'
    factory = trace.battle.atomic_op_factory
    operations = [
        factory.get_atomic_op(OperationDef(guarded(action) if wrapped else action), team_names=TEAM),
        factory.get_atomic_op(OperationDef({'op_name': '设置状态', 'state': marker})),
    ]
    trace.observe(ASSIST)
    pipe.response = 'ERROR denied'
    assert OperationExecutor(operations, time.time()).run_async().result(timeout=3) is False
    service = trace.battle.state_record_service
    assert service.get_state_recorder(marker).last_record_time <= 0
    assert not trace.controller._touch_held
    assert pipe.writes == ['press 1 0']

    trace.observe(ASSIST)
    pipe.response = 'OK'
    assert OperationExecutor(operations, time.time()).run_async().result(timeout=3) is True
    assert service.get_state_recorder(marker).last_record_time > 0
    assert not trace.controller._touch_held
    assert pipe.writes == ['press 1 0', 'press 1 0', 'release 1 0']


def test_unacknowledged_press_closes_original_helper_and_stops_fan(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service
    service.update_state(StateRecord('维琳娜-风华', frame(trace, 2), 90))
    pipe.response = 'timeout'
    def open_second_client() -> None:
        pytest.fail('An unacknowledged press must be cleaned up on its original client.')

    def lose_press_acknowledgement() -> None:
        monkeypatch.setattr(trace.controller, '_get_mac_virtual_hid_mouse', open_second_client)

    pipe.on_ack = lose_press_acknowledgement
    fan = match(automatic, 'Eye of the Storm').run_async()
    with pytest.raises(RuntimeError, match='Mouse press was not acknowledged'):
        fan.result(timeout=3)
    assert pipe.writes == ['press 1 0']
    assert pipe.closed_pipes == 1 and not pipe.mouse.is_running()
    assert service.get_state_recorder('自定义-Fan input returned').last_record_time <= 0
    assert not trace.controller._touch_held


@pytest.mark.parametrize('first_next', ['OK', 'ERROR locked', 'timeout'])
def test_automatic_reconciles_a_missed_assist_and_next(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, first_next: str,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    service = battle.state_record_service
    frame(trace, 2)
    trace.observe('自定义-First fan attempted')
    trace.observe('自定义-Fan input returned')
    service.update_state(StateRecord('维琳娜-风华', time.time(), 0))
    observe_assist(trace)
    trace.observe(ASSIST)
    trace.observe(f'快速支援-{TEAM[1]}')
    assert match(automatic, 'Return to Phoenix', ASSIST).run_async().result(timeout=3)
    assert battle.playcover_prompt_pending(time.time())
    assert automatic._match_scene(automatic.normal_scene, time.time()) == (None, False)

    time.sleep(PROMPT_CONFIRM_SECONDS + .05)
    battle.confirm_playcover_prompt(TEAM[2], frame(trace, 2))
    assert battle._playcover_prompts.pending is None
    service.update_state(StateRecord('自定义-Fan input returned', time.time() - 3.2))

    def observe_unchanged_team() -> None:
        capture = frame(trace, 2)
        service.batch_update_states([
            StateRecord(name, capture, value) for name, value in (
                ('维琳娜-风华', 0), ('蕾米埃尔-虚曜', 3), ('蕾米埃尔-浮晖', 50 if first_next == 'OK' else 0),
            )
        ])

    observe_unchanged_team()
    team = battle.agent_context.team_info
    observed_at = team.observed_at
    pipe.response = first_next
    assert match(automatic, 'Recover via eligible Remielle').run_async().result(timeout=3)
    next_point = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
    assert pipe.positions == [ASSIST_POINT.tuple(), next_point]
    assert team.observed_at == observed_at
    assert automatic.normal_scene.match_execution(time.time()) is None
    if first_next == 'OK':
        assert team.last_touch_at > observed_at
        capture = frame(trace, 0)
        service.update_state(StateRecord('蕾米埃尔-虚曜', capture, 3))
        assert match(automatic, 'Settle after entry').run_async().result(timeout=3)
        assert pipe.positions == [ASSIST_POINT.tuple(), next_point]
        return

    assert team.agent_list[0].agent.agent_name == TEAM[2]
    observe_unchanged_team()
    assert automatic.normal_scene.match_execution(time.time()) is None
    for flag in ('Fan recovery attempted', 'Remielle requested'):
        service.update_state(StateRecord(f'自定义-{flag}', trigger_time_add=3.2))
    time.sleep(.46)
    assert automatic.normal_scene.match_execution(time.time()) is None
    assert pipe.positions == [ASSIST_POINT.tuple(), next_point]

    observe_unchanged_team()
    if first_next == 'timeout':
        pipe.mouse.close()
        pipe.mouse = pipe.new_mouse()
    assert match(automatic, 'Retry one missed Remielle recovery').run_async().result(timeout=3)
    assert pipe.positions == [ASSIST_POINT.tuple(), next_point, next_point]
    service.update_state(StateRecord('自定义-Remielle requested', trigger_time_add=3.2))
    trace.observe('自定义-Phoenix revisited')
    service.update_state(StateRecord('自定义-Entry depletion', time.time() - .7))
    observe_unchanged_team()
    matched = automatic.normal_scene.match_execution(time.time())
    assert matched and 'Build first Windbloom stage' in matched.expr_display
    assert pipe.positions == [ASSIST_POINT.tuple(), next_point, next_point]


@pytest.mark.skipif(not GUIDE.is_file(), reason='The verified player Guide is local.')
@pytest.mark.parametrize('merged', [False, True])
def test_verified_guide_preserves_openers_and_reopens_automatic_copy(
    replay: tuple[Trace, Pipe], merged: bool, templates: TemplateLoader, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, pipe = replay
    source = GUIDE.read_bytes()
    assert hashlib.sha256(source).hexdigest() == GUIDE_SHA256
    guide = yaml.safe_load(source)
    original = deepcopy(guide)
    generated = derive_automatic_rotation(guide)
    assert guide == original
    first_guide = guide['scenes'][0]['handlers'][0]['sub_handlers']
    first_automatic = generated['scenes'][0]['handlers'][0]['sub_handlers']
    for name in ('Spend observed Voidflare', 'Shift after refill'):
        original_hold = next(h['operations'] for h in first_guide if h['debug_name'] == name)
        generated_hold = next(h['operations'] for h in first_automatic if h['debug_name'] == name)
        unwrapped_hold = [action for action in generated_hold if action.get('state') != HOLD_IN_PROGRESS]
        assert unwrapped_hold == original_hold
        assert [action['press'] for action in generated_hold if 'press' in action] == [2.0]
    validate_touch_preset(generated)
    assert save_new(PRESET_NAME, generated) == PRESET_NAME
    assert load_draft(PRESET_NAME, use_merged_file=merged) == generated
    op = AutoBattleOperator(trace.battle, 'auto_battle', PRESET_NAME, read_from_merged=merged)
    trace.battle.auto_op = op
    op.init()
    try:
        trace.battle.ctx.template_loader = templates
        trace.battle.last_check_in_battle = True
        holds: list[float] = []
        monkeypatch.setattr(trace.controller, 'normal_attack', lambda **request: (
            holds.append(request['press_time']) if request['press'] and not request['release'] else None
        ))
        screen = assist_screen(templates)
        capture = frame(trace, 2)
        trace.battle._observe_playcover_prompts(screen, capture, in_battle=True)
        assert op.trigger_2_scene[ASSIST].match_execution(time.time()) is None
        trace.observe('自定义-Phoenix observed')

        def gauges(**states: int) -> None:
            trace.battle.state_record_service.batch_update_states([
                StateRecord(name, time.time(), value) for name, value in states.items()
            ])

        for index in range(2):
            if index:
                assert match(op, 'Request Velina for return window').run_async().result(timeout=3)
                assert pipe.positions[-1] == trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
                frame(trace, 2)
                gauges(**{'维琳娜-风华': 46})
                assert match(op, 'Observe Velina').run_async().result(timeout=3)
            capture = frame(trace, 2)
            gauges(**{'维琳娜-风华': 46, '蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 90})
            assert match(op, 'Build second Windbloom stage').run_async().result(timeout=3)
            assert pipe.positions[-1] == trace.controller.TOUCH_BUTTON_POS['special_attack'].tuple()
            assert op.normal_scene.match_execution(time.time()) is None
            frame(trace, 2)
            gauges(**{'维琳娜-风华': 90})
            assert match(op, 'Eye of the Storm').run_async().result(timeout=3)
            assert holds == [2.5] * (index + 1)
            capture = frame(trace, 2)
            gauges(**{'维琳娜-风华': 0})
            trace.battle._observe_playcover_prompts(screen, capture, in_battle=True)
            assert match(op, 'Return to Phoenix', ASSIST).run_async().result(timeout=3)
            assert pipe.positions.count(ASSIST_POINT.tuple()) == index + 1
            assert trace.battle.playcover_prompt_pending(time.time())
            assert op._match_scene(op.normal_scene, time.time()) == (None, False)
            trace.battle.confirm_playcover_prompt(TEAM[1], frame(trace, 1))
            assert not trace.battle.playcover_prompt_pending(time.time())
            trace.battle._playcover_prompts.observe(PromptSample(time.time(), 0))
            gauges(**{'菲欧妮-燔焰': 0, '维琳娜-风华': 0})
            assert match(op, 'Check Reserve Windbloom drop').run_async().result(timeout=3)
            frame(trace, 1)
            gauges(**{'菲欧妮-燔焰': 0, '维琳娜-风华': 0})
            trace.battle._playcover_prompts.observe(PromptSample(time.time(), 0))
            assert match(op, 'Confirm Phoenix return after fan').run_async().result(timeout=3)
            frame(trace, 1)
            gauges(**{'菲欧妮-燔焰': 0, '维琳娜-风华': 0, '蕾米埃尔-虚曜': 3, '蕾米埃尔-浮晖': 50})

        frame(trace, 0)
        gauges(**{'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 100})
        now = time.time()
        service = trace.battle.state_record_service
        service.batch_update_states([
            StateRecord('自定义-Shift attempted', now - 5.2),
            StateRecord('自定义-Shift input returned', now - 3.2),
            StateRecord('自定义-Phoenix requested', now - 3.1),
        ])
        pipe.response = 'ERROR locked'
        assert match(op, 'Retry one missed Phoenix handoff').run_async().result(timeout=3)
        assert trace.battle.agent_context.team_info.agent_list[0].agent.agent_name == TEAM[0]
        assert op.normal_scene.match_execution(time.time()) is None

        pipe.response = 'OK'
        frame(trace, 1)
        gauges(**{'菲欧妮-燔焰': 0, '维琳娜-风华': 90})
        assert match(op, 'Observe Phoenix').run_async().result(timeout=3)
        frame(trace, 1)
        gauges(**{'菲欧妮-燔焰': 0, '维琳娜-风华': 90})
        service.update_state(StateRecord('自定义-Fan attempted', time.time() - 4))
        assert match(op, 'Return to Velina after an interrupted fan').run_async().result(timeout=3)
    finally:
        op.dispose()
    assert GUIDE.read_bytes() == source


def write_states(
    op: AutoBattleOperator,
    now: float,
    states: dict[str, int | None],
    ages: dict[str, float] | None = None,
) -> None:
    ages = ages or {}
    op.state_record_service.batch_update_states([
        StateRecord(name, now - ages.get(name, 0), value)
        for name, value in states.items()
    ])


def observe_velina_front(trace: Trace, op: AutoBattleOperator, windbloom: int) -> float:
    frame(trace, 2)
    now = time.time()
    write_states(op, now, {'维琳娜-风华': windbloom})
    return now


def assert_normal_match(op: AutoBattleOperator, now: float, label: str) -> None:
    info = op.normal_scene.match_execution(now)
    assert info is not None and label in info.expr_display


def test_velina_ultimate_matches_after_observe_velina(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_velina_front(trace, automatic, 95)
    write_states(automatic, now, {'维琳娜-终结技可用': 1})
    assert_normal_match(automatic, now, 'Velina Ultimate when ready')


def test_velina_ultimate_waits_for_recent_fan_return(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_velina_front(trace, automatic, 95)
    write_states(
        automatic,
        now,
        {'维琳娜-终结技可用': 1, '自定义-Fan input returned': 1},
        {'自定义-Fan input returned': 1},
    )
    info = automatic.normal_scene.match_execution(now)
    assert info is None or 'Velina Ultimate when ready' not in info.expr_display


def test_velina_ultimate_is_throttled_and_falls_back_to_fan(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_velina_front(trace, automatic, 95)
    write_states(
        automatic,
        now,
        {'维琳娜-终结技可用': 1, '自定义-Velina Ultimate attempted': 1},
        {'自定义-Velina Ultimate attempted': 2},
    )
    assert_normal_match(automatic, now, 'Eye of the Storm')


def test_velina_without_ultimate_keeps_fan_routing(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_velina_front(trace, automatic, 95)
    assert_normal_match(automatic, now, 'Eye of the Storm')


def observe_phoenix_front(
    trace: Trace,
    op: AutoBattleOperator,
    first_ex_age: float,
    second_ex_age: float | None = None,
) -> float:
    frame(trace, 1)
    now = time.time()
    states: dict[str, int | None] = {
        '菲欧妮-燔焰': 0,
        '维琳娜-风华': 0,
        '菲欧妮-特殊技可用': 1,
        '自定义-Phoenix observed': 1,
        '自定义-Phoenix EX attempted': 1,
    }
    ages = {'自定义-Phoenix EX attempted': first_ex_age}
    if second_ex_age is not None:
        states['自定义-Phoenix second EX attempted'] = 1
        ages['自定义-Phoenix second EX attempted'] = second_ex_age
    write_states(op, now, states, ages)
    return now


def test_phoenix_second_special_matches_after_first_input_settles(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_phoenix_front(trace, automatic, 1.5)
    assert_normal_match(automatic, now, 'Try a second ready Special')


def test_phoenix_second_special_waits_one_second(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_phoenix_front(trace, automatic, 0.3)
    assert_normal_match(automatic, now, 'Build Pyre with Basic')


def test_phoenix_second_special_runs_once(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_phoenix_front(trace, automatic, 1.5, second_ex_age=0.5)
    assert_normal_match(automatic, now, 'Build Pyre with Basic')


@pytest.mark.skipif(not GUIDE.is_file(), reason='The verified player Guide is local.')
def test_generated_rotation_preserves_existing_order_and_reset_flags() -> None:
    source = GUIDE.read_bytes()
    assert hashlib.sha256(source).hexdigest() == GUIDE_SHA256
    generated = derive_automatic_rotation(yaml.safe_load(source))
    validate_touch_preset(generated)
    baseline = {
        'Remielle': [
            'Settle after entry',
            'Reconsider a contradicted shift once',
            'Reuse stored pips before spending',
            'Spend observed Voidflare',
            'Retry a spend that left Voidflare',
            'Check Empty pips',
            'Shift after refill',
            'Retry one interrupted Shift after Chain',
            'Discard Empty pips',
            'Request Phoenix',
            'Recover one Phoenix handoff after missed Chain',
            'Retry one missed Phoenix handoff from fresh Remielle',
            'Pause after a second contradiction',
            'Request Phoenix again after a stalled Shift',
            'Basic attack while nothing else applies',
        ],
        'Phoenix': [
            'Observe Phoenix',
            'Check Reserve Windbloom drop',
            'Confirm Phoenix return after fan',
            'Discard Reserve Windbloom drop',
            'Return to Velina after an interrupted fan without gauge spend',
            'Check Low Pyre',
            'Rearm after Pyre falls',
            'Discard Low Pyre',
            'Delayed Basic on fresh Phoenix',
            'Ultimate before Basic',
            'Purifying Flame with recent anomaly',
            'Request Velina for return window',
            'Check Reserve depletion',
            'Request Velina after depletion',
            'Discard Reserve depletion',
            'Request Velina for setup',
            'Try one Ascension',
            'Try one ready Special',
            'Build Pyre with Basic',
        ],
        'Velina': [
            'Observe Velina',
            'Recover via eligible Remielle after the fan',
            'Retry one missed Remielle recovery after the fan',
            'Rearm Velina after a missed reverse assist',
            'Request Remielle on observed stock',
            'Check Entry depletion',
            'Request Remielle after depletion',
            'Discard Entry depletion',
            'Check Low Windbloom',
            'Rearm after Windbloom falls',
            'Discard Low Windbloom',
            'Eye of the Storm',
            'Build first Windbloom stage',
            'Build second Windbloom stage',
            'Build Velina energy after a missed reverse assist',
        ],
    }
    handlers = {
        parent['debug_name']: parent['sub_handlers']
        for parent in generated['scenes'][0]['handlers']
    }
    for parent, expected in baseline.items():
        names = [handler['debug_name'] for handler in handlers[parent]]
        assert [name for name in names if name in expected] == expected

    phoenix_names = [handler['debug_name'] for handler in handlers['Phoenix']]
    assert phoenix_names.index('Try a second ready Special') == phoenix_names.index('Try one ready Special') + 1
    second_special = handlers['Phoenix'][phoenix_names.index('Try a second ready Special')]
    assert {
        'op_name': '清除状态',
        'state': '自定义-Ascension attempted',
    } in second_special['operations']

    velina_names = [handler['debug_name'] for handler in handlers['Velina']]
    assert velina_names.index('Velina Ultimate when ready') == velina_names.index('Observe Velina') + 1
    observe_velina = handlers['Velina'][velina_names.index('Observe Velina')]
    assert {
        'op_name': '清除状态',
        'state': '自定义-Phoenix second EX attempted',
    } in observe_velina['operations']

    remielle_names = [handler['debug_name'] for handler in handlers['Remielle']]
    retry_spend = handlers['Remielle'][remielle_names.index('Retry a spend that left Voidflare')]
    assert retry_spend['operations'] == [
        {'op_name': '清除状态', 'state': '自定义-Spend attempted'},
        {'op_name': '等待秒数', 'seconds': 0.1},
    ]
    stalled_shift = handlers['Remielle'][remielle_names.index('Request Phoenix again after a stalled Shift')]
    assert stalled_shift['operations'] == [
        {'op_name': '设置状态', 'state': '自定义-Phoenix requested'},
        {'op_name': '按键-切换角色-下一个', 'post_delay': 0.8},
    ]
    basic_fallback = handlers['Remielle'][remielle_names.index('Basic attack while nothing else applies')]
    assert basic_fallback['operations'] == [{'op_name': '按键-普通攻击', 'post_delay': 0.5}]

    assist_handlers = generated['scenes'][2]['handlers']
    assist_names = [handler['debug_name'] for handler in assist_handlers]
    assert assist_names == [
        'Return to Phoenix on the reverse assist',
        'Accept a stocked Remielle entry assist',
        'Accept Phoenix assist after Shift',
    ]
    assert assist_handlers[-1]['operations'] == [
        {'op_name': '设置状态', 'state': '自定义-Phoenix requested'},
        {'op_name': PromptAction.ASSIST.value, 'prompt_agent': '菲欧妮'},
    ]


def match_dodge_scene(op: AutoBattleOperator, now: float) -> ExecutionInfo | None:
    return op.trigger_2_scene[DODGE_YELLOW].match_execution(now)


def write_flash(
    op: AutoBattleOperator,
    flash: str = DODGE_YELLOW,
    age: float = 0.1,
    extra: dict[str, int | None] | None = None,
    extra_ages: dict[str, float] | None = None,
) -> float:
    now = time.time()
    states = {flash: 1, **(extra or {})}
    ages = {flash: age, **(extra_ages or {})}
    write_states(op, now, states, ages)
    return now


def assert_dodge_matches(op: AutoBattleOperator, now: float) -> None:
    info = match_dodge_scene(op, now)
    assert info is not None and 'Dodge attack flash outside holds' in info.expr_display


def assert_dodge_does_not_match(op: AutoBattleOperator, now: float) -> None:
    assert match_dodge_scene(op, now) is None


def test_dodge_yellow_flash_matches_outside_holds(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    now = write_flash(automatic)
    assert_dodge_matches(automatic, now)


def test_dodge_red_flash_matches_outside_holds(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    now = write_flash(automatic, flash=DODGE_RED)
    assert_dodge_matches(automatic, now)


def test_dodge_waits_for_active_hold_marker(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    now = write_flash(
        automatic,
        extra={HOLD_IN_PROGRESS: 1},
        extra_ages={HOLD_IN_PROGRESS: 1},
    )
    assert_dodge_does_not_match(automatic, now)


def test_dodge_ignores_stale_hold_marker(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    now = write_flash(
        automatic,
        extra={HOLD_IN_PROGRESS: 1},
        extra_ages={HOLD_IN_PROGRESS: 3.5},
    )
    assert_dodge_matches(automatic, now)


def test_dodge_waits_for_recent_fan_return(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    now = write_flash(
        automatic,
        extra={'自定义-Fan input returned': 1},
        extra_ages={'自定义-Fan input returned': 1},
    )
    assert_dodge_does_not_match(automatic, now)


@pytest.mark.parametrize('flag', ['Phoenix requested', 'Velina requested', 'Remielle requested'])
def test_dodge_waits_for_pending_swap(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, flag: str,
) -> None:
    name = f'自定义-{flag}'
    now = write_flash(automatic, extra={name: 1}, extra_ages={name: 0.5})
    assert_dodge_does_not_match(automatic, now)


@pytest.mark.parametrize('prompt', [CHAIN, ASSIST], ids=['chain', 'quick-assist'])
def test_dodge_waits_for_combat_prompt(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, prompt: str,
) -> None:
    now = write_flash(automatic, extra={prompt: 1})
    assert_dodge_does_not_match(automatic, now)


def test_dodge_ignores_stale_flash(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    now = write_flash(automatic, age=0.5)
    assert_dodge_does_not_match(automatic, now)


@pytest.mark.skipif(not GUIDE.is_file(), reason='The verified player Guide is local.')
def test_generated_rotation_marks_timed_holds_and_orders_scene_priorities() -> None:
    generated = derive_automatic_rotation(yaml.safe_load(GUIDE.read_bytes()))
    validate_touch_preset(generated)
    set_marker = {'op_name': '设置状态', 'state': HOLD_IN_PROGRESS}
    clear_marker = {'op_name': '清除状态', 'state': HOLD_IN_PROGRESS}
    holds = 0
    for parent in generated['scenes'][0]['handlers']:
        for handler in parent['sub_handlers']:
            operations = handler.get('operations', [])
            for index, operation in enumerate(operations):
                if operation == set_marker:
                    assert index + 2 < len(operations)
                    assert operations[index + 2] == clear_marker
                    assert operations[index + 1].get('press', 0) >= 1.0
                if operation == clear_marker:
                    assert index >= 2
                    assert operations[index - 2] == set_marker
                    assert operations[index - 1].get('press', 0) >= 1.0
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
                    assert wrapped, (parent['debug_name'], handler['debug_name'], operation)
                else:
                    assert not wrapped, (parent['debug_name'], handler['debug_name'], operation)
    assert holds >= 5

    scenes = generated['scenes']
    dodge = next(scene for scene in scenes if DODGE_YELLOW in scene['triggers'])
    assist = next(scene for scene in scenes if ASSIST in scene['triggers'])
    chain = next(scene for scene in scenes if CHAIN in scene['triggers'])
    assert (scenes[0]['priority'], dodge['priority'], assist['priority'], chain['priority']) == (10, 50, 80, 100)
    assert scenes[0]['priority'] < dodge['priority'] < assist['priority'] < chain['priority']


def test_dodge_trigger_waits_for_running_hold_then_dispatches_once(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, pipe = replay
    service = trace.battle.state_record_service
    captured_at = frame(trace)
    service.batch_update_states([
        StateRecord('蕾米埃尔-虚曜', captured_at, 0),
        StateRecord('蕾米埃尔-浮晖', captured_at, 97),
    ])
    service.update_state(StateRecord('自定义-Empty pips', time.time() - 0.6))
    info = automatic.normal_scene.match_execution(time.time())
    assert info is not None and 'Shift after refill' in info.expr_display
    info.priority = automatic.normal_scene.priority
    automatic.is_running = True
    with automatic._task_lock:
        hold_future = automatic._start_task(info, id(automatic.normal_scene), time.time())
    hold_future.add_done_callback(automatic._on_task_done)
    try:
        deadline = time.monotonic() + 1
        while not pipe.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert pipe.writes == ['press 1 0']
        assert automatic._task_future is hold_future and not hold_future.done()
        hold_recorder = service.get_state_recorder(HOLD_IN_PROGRESS)
        assert hold_recorder is not None and hold_recorder.last_record_time > 0

        service._update_state_recorder(StateRecord(DODGE_YELLOW, time.time()))
        automatic._trigger_scene(DODGE_YELLOW)
        assert pipe.writes == ['press 1 0']
        assert automatic._task_future is hold_future and not hold_future.done()

        assert hold_future.result(timeout=4)
        assert pipe.writes == ['press 1 0', 'release 1 0']
        assert hold_recorder.last_record_time <= 0

        service._update_state_recorder(StateRecord(DODGE_YELLOW, time.time()))
        automatic._trigger_scene(DODGE_YELLOW)
        deadline = time.monotonic() + 2
        while 'click 1 100' not in pipe.writes and time.monotonic() < deadline:
            time.sleep(0.005)
        assert pipe.writes == ['press 1 0', 'release 1 0', 'click 1 100']
    finally:
        automatic.stop_running()


def observe_remielle_front(trace: Trace, op: AutoBattleOperator) -> float:
    frame(trace, 0)
    return time.time()


def write_remielle_gauges(
    op: AutoBattleOperator,
    now: float,
    pips: int,
    radiance: int,
    extra: dict[str, int | None] | None = None,
    extra_ages: dict[str, float] | None = None,
) -> None:
    states = {'蕾米埃尔-虚曜': pips, '蕾米埃尔-浮晖': radiance, **(extra or {})}
    write_states(op, now, states, extra_ages)


def assert_assist_match(op: AutoBattleOperator, now: float, label: str) -> None:
    info = op.trigger_2_scene[ASSIST].match_execution(now)
    assert info is not None and label in info.expr_display


def test_stalled_spend_matches_retry_after_four_seconds(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_remielle_front(trace, automatic)
    write_remielle_gauges(
        automatic, now, 3, 0, {'自定义-Spend attempted': 1}, {'自定义-Spend attempted': 5},
    )
    assert_normal_match(automatic, now, 'Retry a spend that left Voidflare')
    automatic.state_record_service.batch_update_states([
        StateRecord('自定义-Spend attempted', 0, is_clear=True),
    ])
    assert_normal_match(automatic, now, 'Spend observed Voidflare')


def test_recent_spend_does_not_match_retry(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_remielle_front(trace, automatic)
    write_remielle_gauges(
        automatic, now, 3, 0, {'自定义-Spend attempted': 1}, {'自定义-Spend attempted': 2},
    )
    info = automatic.normal_scene.match_execution(now)
    assert info is None or 'Retry a spend that left Voidflare' not in info.expr_display


def test_phoenix_assist_after_shift_matches(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_remielle_front(trace, automatic)
    write_states(automatic, now, {
        ASSIST: 1,
        '快速支援-菲欧妮': 1,
        '自定义-Shift attempted': 1,
        '自定义-Shift input returned': 1,
    })
    assert_assist_match(automatic, now, 'Accept Phoenix assist after Shift')


def test_phoenix_assist_after_shift_requires_shift(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_remielle_front(trace, automatic)
    write_states(automatic, now, {
        ASSIST: 1,
        '快速支援-菲欧妮': 1,
        '自定义-Shift input returned': 1,
    })
    assert automatic.trigger_2_scene[ASSIST].match_execution(now) is None


def test_reverse_assist_routing_is_unchanged(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    frame(trace, 2)
    now = time.time()
    write_states(automatic, now, {
        ASSIST: 1,
        '快速支援-菲欧妮': 1,
        '自定义-Fan input returned': 1,
        '维琳娜-风华': 0,
    })
    assert_assist_match(automatic, now, 'Return to Phoenix on the reverse assist')


def test_stocked_remielle_assist_routing_is_unchanged(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    frame(trace, 1)
    now = time.time()
    write_states(automatic, now, {
        ASSIST: 1,
        '快速支援-蕾米埃尔': 1,
        '自定义-Phoenix revisited': 1,
        '蕾米埃尔-虚曜': 3,
        '蕾米埃尔-浮晖': 50,
    })
    assert_assist_match(automatic, now, 'Accept a stocked Remielle entry assist')


def test_stalled_shift_requests_phoenix_again(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_remielle_front(trace, automatic)
    write_remielle_gauges(
        automatic,
        now,
        0,
        97,
        {'自定义-Shift attempted': 1, '自定义-Shift input returned': 1},
        {'自定义-Shift attempted': 9, '自定义-Shift input returned': 7},
    )
    assert_normal_match(automatic, now, 'Request Phoenix again after a stalled Shift')


def test_stalled_shift_does_not_duplicate_recent_phoenix_request(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_remielle_front(trace, automatic)
    write_remielle_gauges(
        automatic,
        now,
        0,
        97,
        {
            '自定义-Shift attempted': 1,
            '自定义-Shift input returned': 1,
            '自定义-Phoenix requested': 1,
        },
        {
            '自定义-Shift attempted': 9,
            '自定义-Shift input returned': 7,
            '自定义-Phoenix requested': 1,
        },
    )
    info = automatic.normal_scene.match_execution(now)
    assert info is None or 'Request Phoenix again after a stalled Shift' not in info.expr_display


def test_basic_fallback_matches_when_no_rotation_rule_applies(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_remielle_front(trace, automatic)
    write_remielle_gauges(automatic, now, 0, 50)
    assert_normal_match(automatic, now, 'Basic attack while nothing else applies')


def test_basic_fallback_waits_while_shift_is_active(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    now = observe_remielle_front(trace, automatic)
    write_remielle_gauges(
        automatic, now, 0, 50, {'自定义-Shift attempted': 1}, {'自定义-Shift attempted': 0.2},
    )
    info = automatic.normal_scene.match_execution(now)
    assert info is None or 'Basic attack while nothing else applies' not in info.expr_display


def write_remielle_team(op: AutoBattleOperator, now: float) -> None:
    write_states(op, now, {
        '前台-蕾米埃尔': 1,
        '后台-1-菲欧妮': 1,
        '后台-2-维琳娜': 1,
    })


def test_run_a_spend_deadlock_recovers_within_five_seconds(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    frame(trace, 0)
    start = time.time()
    automatic.state_record_service.batch_update_states([
        StateRecord('自定义-Spend attempted', start),
    ])
    retry_at = start + 4.1
    write_remielle_team(automatic, retry_at)
    write_remielle_gauges(automatic, retry_at, 3, 0)
    assert_normal_match(automatic, retry_at, 'Retry a spend that left Voidflare')
    assert retry_at - start < 5
    automatic.state_record_service.batch_update_states([
        StateRecord('自定义-Spend attempted', 0, is_clear=True),
    ])
    assert_normal_match(automatic, retry_at, 'Spend observed Voidflare')


def test_run_b_shift_assist_matches_within_one_second(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
) -> None:
    trace, _pipe = replay
    frame(trace, 0)
    shift_returned_at = time.time()
    checked_at = shift_returned_at + 0.2
    write_states(
        automatic,
        checked_at,
        {
            ASSIST: 1,
            '快速支援-菲欧妮': 1,
            '自定义-Shift attempted': 1,
            '自定义-Shift input returned': 1,
        },
        {'自定义-Shift attempted': 2.2, '自定义-Shift input returned': 0.2},
    )
    assert_assist_match(automatic, checked_at, 'Accept Phoenix assist after Shift')
    assert checked_at - shift_returned_at < 1


def test_button_input_trace_records_dodge_cue_write_and_ack(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    trace, pipe = replay
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    service = trace.battle.state_record_service
    cue_at = time.time() - 0.05
    cue = StateRecord(DODGE_YELLOW, cue_at)
    service._update_state_recorder(cue)
    automatic.is_running = True
    try:
        automatic._trigger_scene(DODGE_YELLOW, _QueuedTrigger(automatic._run_stop, cue, False))
        deadline = time.monotonic() + 2
        while 'click 1 100' not in pipe.writes and time.monotonic() < deadline:
            time.sleep(0.005)
    finally:
        automatic.stop_running()
    assert pipe.writes == ['click 1 100']
    messages = [message for message in caplog.messages if message.startswith('PlayCover trace button_input ')]
    assert len(messages) == 1
    message = messages[0]
    assert "action='按键-闪避'" in message
    assert 'acknowledged=True' in message
    assert "outcome='acknowledged'" in message
    assert f"cue_state='{DODGE_YELLOW}'" in message
    assert f'cue_recorded_at={cue_at}' in message
    assert 'submitted_at=None' not in message


def test_button_input_trace_records_ultimate_write_and_ack(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    trace, pipe = replay
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    trace.battle.atomic_op_factory.get_atomic_op(
        OperationDef({'op_name': Battle.BTN_ULTIMATE.value}), team_names=TEAM,
    ).execute()
    assert pipe.writes == ['click 1 100']
    messages = [message for message in caplog.messages if message.startswith('PlayCover trace button_input ')]
    assert len(messages) == 1
    message = messages[0]
    assert "action='按键-终结技'" in message
    assert 'acknowledged=True' in message
    assert "outcome='acknowledged'" in message
    assert 'submitted_at=None' not in message
    assert 'cue_state=' not in message


def test_dodge_rejected_trace_lists_guards_once_per_second(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    trace, pipe = replay
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    service = trace.battle.state_record_service
    cue_at = time.time() - 0.05
    service.batch_update_states([
        StateRecord(DODGE_YELLOW, cue_at),
        StateRecord(HOLD_IN_PROGRESS, cue_at),
    ])
    automatic.is_running = True
    try:
        automatic._trigger_scene(DODGE_YELLOW)
        automatic._trigger_scene(DODGE_YELLOW)
    finally:
        automatic.stop_running()
    assert pipe.writes == []
    messages = [message for message in caplog.messages if message.startswith('PlayCover trace dodge_rejected ')]
    assert len(messages) == 1
    message = messages[0]
    assert f"trigger='{DODGE_YELLOW}'" in message
    assert f'cue_recorded_at={cue_at}' in message
    assert "'hold_marker_active': True" in message
    assert "'fan_window_active': False" in message
    assert "'phoenix_requested_active': False" in message
    assert "'velina_requested_active': False" in message
    assert "'remielle_requested_active': False" in message
    assert "'chain_prompt_active': False" in message
    assert "'assist_prompt_active': False" in message
    assert "'cue_age_ok': True" in message


READY_RESERVE_DESC = SOURCE / 'config' / 'combo_teams' / 'remielle_ready_reserve.combo.yml'
OBSERVED_HUD = Battle.STATUS_OBSERVED_HUD.value


def ready_reserve_operator(trace: Trace, monkeypatch: pytest.MonkeyPatch, name: str) -> AutoBattleOperator:
    monkeypatch.setattr(wait, 'threading', SimpleNamespace(Event=FastWait))
    preset = compile_team_description(load_team_description(READY_RESERVE_DESC))
    save_new(name, preset)
    op = AutoBattleOperator(trace.battle, 'auto_battle', name)
    trace.battle.auto_op = op
    op.init()
    return op


def observe_ready_hud(
    trace: Trace,
    slot: int,
    *,
    special: tuple[int, int, int] = (0, 0, 0),
    ultimate: tuple[int, int, int] = (0, 0, 0),
    gauges: dict[str, int] | None = None,
) -> float:
    team = trace.battle.agent_context.team_info
    when = time.time()
    while when <= team.last_touch_at:
        time.sleep(0.0005)
        when = time.time()
    ordered_names = TEAM[slot:] + TEAM[:slot]
    agents = [(AGENTS[name], None) for name in ordered_names]
    assert team.update_agent_list(agents, [0] * 3, list(special), list(ultimate), when)
    records = trace.battle.agent_context._get_agent_state_records(when)
    for state, value in (gauges or {}).items():
        records.append(StateRecord(state, when, value))
    trace.battle.state_record_service.batch_update_states(records)
    return when


def execute_normal(op: AutoBattleOperator, label: str) -> None:
    info = op.normal_scene.match_execution(time.time())
    assert info is not None and label in info.expr_display
    assert OperationExecutor(info.op_list, time.time()).run_async().result(timeout=3)



def execute_info(info: ExecutionInfo) -> None:
    assert OperationExecutor(info.op_list, time.time()).run_async().result(timeout=3)


def ready_reserve_gauge_values(**updates: int) -> dict[str, int]:
    values = {
        '蕾米埃尔-虚曜': 0,
        '蕾米埃尔-浮晖': 0,
        '维琳娜-风华': 0,
        '菲欧妮-燔焰': 0,
        '菲欧妮-升变': 0,
    }
    values.update(updates)
    return values


def drive_real_phoenix_round_trip(trace: Trace, pipe: Pipe, op: AutoBattleOperator) -> None:
    """Establish a Phoenix visit through real routing, then return to Remielle."""
    empty_gauges = ready_reserve_gauge_values()
    stocked_gauges = ready_reserve_gauge_values(**{'蕾米埃尔-虚曜': 1})
    observe_ready_hud(trace, 0, special=(0, 1, 0), gauges=empty_gauges)
    execute_normal(op, 'Route to ready Phoenix in slot 1')

    time.sleep(0.11)
    observe_ready_hud(trace, 1, gauges=stocked_gauges)
    execute_normal(op, 'Observe Phoenix')
    execute_normal(op, 'Route to Remielle via Velina (hop 1)')

    time.sleep(0.11)
    observe_ready_hud(trace, 2, gauges=stocked_gauges)
    execute_normal(op, 'Continue route via Velina to Remielle (hop 2)')

    time.sleep(0.11)
    observe_ready_hud(trace, 0, gauges=empty_gauges)
    execute_normal(op, 'Settle after entry')
    service = trace.battle.state_record_service
    assert service.get_state_recorder('自定义-Phoenix observed').last_record_time > 0
    pipe.positions.clear()


def observed_hud_record(trace: Trace):
    return trace.battle.state_record_service.get_state_recorder(OBSERVED_HUD)


def test_ready_reserve_ack_and_prediction_alone_do_not_unlock_routing(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve boundary')
    try:
        observe_ready_hud(
            trace,
            0,
            special=(0, 0, 1),
            gauges={'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0},
        )
        assert observed_hud_record(trace).last_record_time > 0
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        assert pipe.writes == ['click 1 100']
        assert observed_hud_record(trace).last_record_time == 0
        assert op.normal_scene.match_execution(time.time()) is None

        # Keyboard-style prediction publishes a front but still clears the observed-only HUD state.
        team = trace.battle.agent_context.team_info
        started = time.time()
        order = team.next_agent_order()
        records = trace.battle.agent_context.finish_next_input(started, order, touch=False, check_agent=True)
        trace.battle.state_record_service.batch_update_states(records)
        predicted_name = order[0].agent.agent_name
        assert trace.battle.state_record_service.get_state_recorder(f'前台-{predicted_name}').last_record_time > 0
        assert observed_hud_record(trace).last_record_time == 0
        assert op.normal_scene.match_execution(time.time()) is None
    finally:
        op.dispose()


def test_ready_reserve_confirmed_two_hop_route_waits_for_each_observed_hud(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve confirmed route')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        assert pipe.writes == ['click 1 100']
        service = trace.battle.state_record_service
        assert service.get_state_recorder('后台-1-菲欧妮').last_record_time == 0
        assert service.get_state_recorder('后台-菲欧妮').last_record_time == 0
        assert op.normal_scene.match_execution(time.time()) is None

        observe_ready_hud(trace, 1, special=(0, 1, 0), gauges=gauges)
        execute_normal(op, 'Continue route via Phoenix to Velina (hop 2)')
        assert pipe.writes == ['click 1 100', 'click 1 100']
        assert op.normal_scene.match_execution(time.time()) is None

        observe_ready_hud(trace, 2, special=(1, 0, 0), gauges=gauges)
        execute_normal(op, 'Settle after entry')
        execute_normal(op, 'Build first Windbloom stage')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions[:2] == [switch_pos, switch_pos]
        assert len(pipe.writes) == 3
        assert pipe.positions[2] != switch_pos
    finally:
        op.dispose()


def test_ready_reserve_rejected_write_never_predicts_or_clears_observation(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve rejected write')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        team = trace.battle.agent_context.team_info
        before_switch = team.switched_at
        intercept(trace, monkeypatch, lambda: False)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        assert pipe.writes == []
        assert team.switched_at == before_switch
        assert team.last_touch_at == -1
        assert observed_hud_record(trace).last_record_time > 0
        assert trace.battle.state_record_service.get_state_recorder(f'前台-{TEAM[1]}').last_record_time < 1

        # The unchanged pre-reject HUD cancels the dangling intent immediately.
        execute_normal(op, 'Cancel unaccepted route from Remielle to Velina via Phoenix')
        service = trace.battle.state_record_service
        assert service.get_state_recorder('自定义-Route Velina via Phoenix').last_record_time == 0
        assert service.get_state_recorder('自定义-Ready reserve route active').last_record_time == 0
        assert service.get_state_recorder('自定义-Throttle route Remielle to Velina').last_record_time > 0
        assert pipe.writes == []
        execute_normal(op, 'Basic attack while nothing else applies')
        assert trace.events.count(REJECT) == 1
    finally:
        op.dispose()


def test_ready_reserve_rejects_stale_equal_incomplete_and_duplicate_hud_frames(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve HUD boundaries')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        initial_at = observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        team = trace.battle.agent_context.team_info
        context = trace.battle.agent_context
        ordered_names = TEAM[1:] + TEAM[:1]
        valid = [(AGENTS[name], None) for name in ordered_names]
        for captured_at in (initial_at, team.last_touch_at):
            assert captured_at <= team.last_touch_at
            assert not team.update_agent_list(valid, [0] * 3, [0, 1, 0], [0] * 3, captured_at)
            assert context._get_agent_state_records(captured_at) == []

        incomplete = valid[:]
        incomplete[1] = (None, None)
        duplicate = [(AGENTS[TEAM[1]], None), (AGENTS[TEAM[1]], None), (AGENTS[TEAM[2]], None)]
        fresh = time.time()
        assert not team.update_agent_list(incomplete, [0] * 3, [0, 1, 0], [0] * 3, fresh)
        assert not team.update_agent_list(duplicate, [0] * 3, [0, 1, 0], [0] * 3, fresh)
        assert observed_hud_record(trace).last_record_time == 0
        assert op.normal_scene.match_execution(time.time()) is None
    finally:
        op.dispose()


def test_ready_reserve_repeated_pre_swap_hud_cancels_without_second_next(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve unaccepted hop')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions == [switch_pos]

        time.sleep(0.46)
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Cancel unaccepted route from Remielle to Velina via Phoenix')
        assert pipe.positions == [switch_pos]
        execute_normal(op, 'Basic attack while nothing else applies')
        assert pipe.positions.count(switch_pos) == 1
        assert any(pos != switch_pos for pos in pipe.positions)
    finally:
        op.dispose()


def test_ready_reserve_lost_target_readiness_cancels_at_intermediate(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve stale target')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        time.sleep(0.11)
        trace.battle.state_record_service.batch_update_states([
            StateRecord('自定义-Phoenix observed', time.time())
        ])
        observe_ready_hud(
            trace, 1, special=(0, 0, 0),
            gauges={**gauges, '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0},
        )
        execute_normal(op, 'Cancel stale route via Phoenix to Velina')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions == [switch_pos]
        same_frame = op.normal_scene.match_execution(time.time())
        assert same_frame is not None and 'Build Pyre with Basic' in same_frame.expr_display
        execute_info(same_frame)
        assert pipe.positions.count(switch_pos) == 1
    finally:
        op.dispose()


def test_ready_reserve_expired_final_request_does_not_run_entry_reset(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve expired arrival')
    try:
        gauges = {
            '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0,
            '维琳娜-风华': 0, '菲欧妮-燔焰': 0,
        }
        observe_ready_hud(trace, 2, gauges=gauges)
        execute_normal(op, 'Route to ready Remielle in slot 1')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions == [switch_pos]
        requested = trace.battle.state_record_service.get_state_recorder('自定义-Remielle requested')
        requested.last_record_time = time.time() - 3.1

        observe_ready_hud(trace, 0, gauges=gauges)
        info = op.normal_scene.match_execution(time.time())
        assert info is not None
        assert 'Settle after entry' not in info.expr_display
        assert pipe.positions == [switch_pos]
    finally:
        op.dispose()


def execute_normal_one_of(op: AutoBattleOperator, labels: tuple[str, ...]) -> str:
    info = op.normal_scene.match_execution(time.time())
    assert info is not None
    matched = next((label for label in labels if label in info.expr_display), None)
    assert matched is not None, info.expr_display
    assert OperationExecutor(info.op_list, time.time()).run_async().result(timeout=3)
    return matched


def test_ready_reserve_real_operator_two_complete_remielle_cycles(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve two cycles')
    ids = ['remielle', 'phoenix', 'velina']
    settle = {
        'remielle': 'Settle after entry',
        'phoenix': 'Observe Phoenix',
        'velina': 'Settle after entry',
    }
    spend = {
        'remielle': 'Spend observed Voidflare',
        'phoenix': 'Try one ready Special',
        'velina': 'Build first Windbloom stage',
    }

    def publish(slot: int, specials: dict[str, int] | None = None, gauges: dict[str, int] | None = None) -> None:
        switched_at = trace.battle.agent_context.team_info.switched_at
        if switched_at > 0:
            remaining = 0.105 - (time.time() - switched_at)
            if remaining > 0:
                time.sleep(remaining)
        ordered_ids = ids[slot:] + ids[:slot]
        values = tuple((specials or {}).get(agent_id, 0) for agent_id in ordered_ids)
        base_gauges = {
            '蕾米埃尔-虚曜': 0,
            '蕾米埃尔-浮晖': 0,
            '菲欧妮-燔焰': 0,
            '菲欧妮-升变': 0,
            '维琳娜-风华': 0,
        }
        base_gauges.update(gauges or {})
        observe_ready_hud(trace, slot, special=values, gauges=base_gauges)

    def arrival_state(agent: str) -> tuple[dict[str, int], dict[str, int]]:
        if agent == 'remielle':
            return {}, {'蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0}
        if agent == 'phoenix':
            return {'phoenix': 1}, {'菲欧妮-升变': 0}
        return {'velina': 1}, {'维琳娜-风华': 0}

    def ready_state(agent: str) -> tuple[dict[str, int], dict[str, int]]:
        return arrival_state(agent)

    def spend_on_arrival(slot: int, agent: str) -> None:
        specials, gauges = arrival_state(agent)
        publish(slot, specials, gauges)
        execute_normal(op, settle[agent])
        execute_normal(op, spend[agent])

    def assert_waiting_for_hud() -> None:
        assert op.normal_scene.match_execution(time.time()) is None

    def direct(route_labels: tuple[str, ...], final_slot: int, final_agent: str) -> None:
        execute_normal_one_of(op, route_labels)
        assert_waiting_for_hud()
        publish(final_slot, *ready_state(final_agent))
        spend_on_arrival(final_slot, final_agent)

    def two_hop(first_label: str, intermediate_slot: int, hop2_label: str, final_slot: int, final_agent: str) -> None:
        execute_normal(op, first_label)
        assert_waiting_for_hud()
        publish(intermediate_slot, *ready_state(final_agent))
        execute_normal(op, hop2_label)
        assert_waiting_for_hud()
        publish(final_slot, *ready_state(final_agent))
        spend_on_arrival(final_slot, final_agent)

    try:
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        # Start already confirmed on Remielle, then measure two full outbound and return cycles.
        publish(0, *arrival_state('remielle'))
        execute_normal(op, 'Spend observed Voidflare')
        for _cycle in range(2):
            # Remielle -> Phoenix is a direct Slot-1 route.
            publish(0, {'phoenix': 1}, {'菲欧妮-升变': 0})
            direct(('Route to ready Phoenix in slot 1',), 1, 'phoenix')

            # Phoenix -> Velina is direct; the explicit setup handoff may legitimately win first.
            publish(1, {'velina': 1}, {'维琳娜-风华': 0})
            direct(('Request Velina for setup', 'Route to ready Velina in slot 1'), 2, 'velina')

            # Velina -> Phoenix is the far reserve: hop through Remielle, then confirm twice.
            publish(2, {'phoenix': 1}, {'菲欧妮-升变': 0})
            two_hop(
                'Route to Phoenix via Remielle (hop 1)',
                0,
                'Continue route via Remielle to Phoenix (hop 2)',
                1,
                'phoenix',
            )

            # Phoenix -> Remielle is also the far reserve: hop through Velina.
            publish(1, {}, {'蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0})
            two_hop(
                'Route to Remielle via Velina (hop 1)',
                2,
                'Continue route via Velina to Remielle (hop 2)',
                0,
                'remielle',
            )

        assert [pos for pos in pipe.positions if pos == switch_pos] == [switch_pos] * 12
    finally:
        op.dispose()


def test_ready_reserve_wrong_intermediate_lineup_cancels_without_second_next(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve wrong intermediate')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions == [switch_pos]

        team = trace.battle.agent_context.team_info
        when = time.time()
        while when <= team.last_touch_at:
            time.sleep(0.0005)
            when = time.time()
        # Phoenix is on field, but the two reserve slots are reversed: Velina is not in slot 1.
        agents = [(AGENTS[name], None) for name in (TEAM[1], TEAM[0], TEAM[2])]
        assert team.update_agent_list(agents, [0] * 3, [0, 0, 1], [0] * 3, when)
        records = trace.battle.agent_context._get_agent_state_records(when)
        wrong_gauges = {**gauges, '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0}
        records.extend(StateRecord(state, when, value) for state, value in wrong_gauges.items())
        records.append(StateRecord('自定义-Phoenix observed', when))
        trace.battle.state_record_service.batch_update_states(records)

        execute_normal(op, 'Cancel stale route via Phoenix to Velina')
        assert pipe.positions == [switch_pos]
        same_frame = op.normal_scene.match_execution(time.time())
        assert same_frame is not None and 'Build Pyre with Basic' in same_frame.expr_display
        execute_info(same_frame)
        assert pipe.positions.count(switch_pos) == 1
    finally:
        op.dispose()


def test_ready_reserve_intervening_chain_cancels_route_then_later_two_hop_succeeds(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve chain interruption')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions == [switch_pos]

        # A fresh repeated origin HUD followed by a real Chain offer interrupts the pending hop.
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        service = trace.battle.state_record_service
        offer_at = time.time()
        assert trace.battle._playcover_prompts.observe(PromptSample(
            offer_at,
            service.started_at,
            ((PromptAction.CHAIN_RIGHT, PromptTarget(TEAM[1], CHAIN_RIGHT)),),
            WINDOW,
        ))
        service.batch_update_states([
            StateRecord(CHAIN, offer_at),
            StateRecord(f'连携技-2-{TEAM[1]}', offer_at),
        ])
        assert match(op, f'Chain from {TEAM[0]} to {TEAM[1]} on right', CHAIN).run_async().result(timeout=3)
        route = service.get_state_recorder('自定义-Route Velina via Phoenix')
        active = service.get_state_recorder('自定义-Ready reserve route active')
        assert route.last_record_time == 0
        assert active.last_record_time == 0
        assert pipe.positions.count(switch_pos) == 1

        # After the Chain lands on Phoenix, a later independent two-hop route still completes.
        time.sleep(0.11)
        observe_ready_hud(
            trace,
            1,
            special=(0, 0, 0),
            gauges={**gauges, '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0},
        )
        service.batch_update_states([
            StateRecord(CHAIN, time.time(), is_clear=True),
            StateRecord(f'连携技-2-{TEAM[1]}', time.time(), is_clear=True),
        ])
        execute_normal(op, 'Observe Phoenix')
        execute_normal(op, 'Route to Remielle via Velina (hop 1)')
        assert pipe.positions.count(switch_pos) == 2

        time.sleep(0.11)
        observe_ready_hud(
            trace,
            2,
            special=(0, 0, 0),
            gauges={**gauges, '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0},
        )
        execute_normal(op, 'Continue route via Velina to Remielle (hop 2)')
        assert pipe.positions.count(switch_pos) == 3
        observe_ready_hud(
            trace,
            0,
            special=(0, 0, 0),
            gauges={**gauges, '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0},
        )
        execute_normal(op, 'Settle after entry')
        execute_normal(op, 'Spend observed Voidflare')
        assert pipe.positions.count(switch_pos) == 3
    finally:
        op.dispose()


def test_ready_reserve_expired_intermediate_intent_never_uses_hop_two(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve expired hop')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions == [switch_pos]
        service = trace.battle.state_record_service
        expired_at = time.time() - 3.1
        service.get_state_recorder('自定义-Route Velina via Phoenix').last_record_time = expired_at
        service.get_state_recorder('自定义-Ready reserve route active').last_record_time = expired_at

        service.batch_update_states([StateRecord('自定义-Phoenix observed', time.time())])
        time.sleep(0.11)
        observe_ready_hud(trace, 1, special=(0, 0, 0), ultimate=(0, 1, 0), gauges=gauges)
        execute_normal(op, 'Cancel stale route via Phoenix to Velina')
        assert service.get_state_recorder('自定义-Velina requested').last_record_time < 1
        same_frame = op.normal_scene.match_execution(time.time())
        assert same_frame is not None and 'Build Pyre with Basic' in same_frame.expr_display
        execute_info(same_frame)
        assert pipe.positions.count(switch_pos) == 1

        # After the cancellation marker and stale frame age out, a fresh observed HUD recovers.
        time.sleep(0.55)
        observe_ready_hud(trace, 1, special=(0, 0, 0), ultimate=(0, 1, 0), gauges=gauges)
        execute_normal(op, 'Route to ready Velina in slot 1')
        assert pipe.positions.count(switch_pos) == 2
        time.sleep(0.11)
        observe_ready_hud(trace, 2, special=(1, 0, 0), ultimate=(0, 0, 0), gauges=gauges)
        execute_normal(op, 'Settle after entry')
        execute_normal(op, 'Build first Windbloom stage')
        assert pipe.positions.count(switch_pos) == 2
    finally:
        op.dispose()


def test_ready_reserve_expired_special_handoff_waits_for_fresh_frame(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve expired special handoff')
    try:
        gauges = ready_reserve_gauge_values()
        drive_real_phoenix_round_trip(trace, pipe, op)
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions == [switch_pos]

        # Let the route age out naturally; no route or visit flags are seeded.
        time.sleep(3.05)
        observe_ready_hud(trace, 1, special=(0, 1, 0), gauges=gauges)
        execute_normal(op, 'Cancel stale route via Phoenix to Velina')
        assert pipe.positions == [switch_pos]

        selections: list[str | None] = []
        for _ in range(3):
            same_frame = op.normal_scene.match_execution(time.time())
            selections.append(same_frame.expr_display if same_frame is not None else None)
            next_writes = 0 if same_frame is None else sum(
                getattr(step, 'op_name', None) == Battle.BTN_SWITCH_NEXT.value
                for step in same_frame.op_list
            )
            assert same_frame is not None and 'Build Pyre with Basic' in same_frame.expr_display, (
                f'selected={selections}, next_writes={next_writes}, positions={pipe.positions}'
            )
            assert pipe.positions == [switch_pos]

        time.sleep(0.55)
        observe_ready_hud(trace, 1, special=(0, 1, 0), gauges=gauges)
        execute_normal(op, 'Request Velina for setup')
        assert pipe.positions == [switch_pos, switch_pos]

        observe_ready_hud(trace, 2, special=(1, 0, 0), gauges=gauges)
        execute_normal(op, 'Settle after entry')
        execute_normal(op, 'Build first Windbloom stage')
        assert pipe.positions.count(switch_pos) == 2
        assert len(pipe.positions) == 3 and pipe.positions[-1] != switch_pos
    finally:
        op.dispose()


def test_ready_reserve_intervening_quick_assist_cancels_route_intent(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve assist interruption')
    service = trace.battle.state_record_service

    def emit_assist(target: str) -> float:
        offer_at = time.time()
        assert trace.battle._playcover_prompts.observe(PromptSample(
            offer_at,
            service.started_at,
            ((PromptAction.ASSIST, PromptTarget(target, ASSIST_POINT)),),
            WINDOW,
        ))
        service.batch_update_states([
            StateRecord(ASSIST, offer_at),
            StateRecord(f'快速支援-{target}', offer_at),
        ])
        return offer_at

    try:
        gauges = {
            '蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0,
            '维琳娜-风华': 100, '菲欧妮-燔焰': 0,
        }
        # Start unseeded on Velina, spend the fan, and use the real reverse assist back to Phoenix.
        observe_ready_hud(trace, 2, special=(1, 0, 0), gauges=gauges)
        execute_normal(op, 'Eye of the Storm')
        observe_ready_hud(trace, 2, special=(0, 0, 0), gauges={**gauges, '维琳娜-风华': 0})
        emit_assist(TEAM[1])
        assert match(op, 'Return to Phoenix on the reverse assist', ASSIST).run_async().result(timeout=3)

        phoenix_seen = observe_ready_hud(trace, 1, special=(0, 0, 0), gauges={**gauges, '维琳娜-风华': 0})
        trace.battle.confirm_playcover_prompt(TEAM[1], phoenix_seen)
        execute_normal(op, 'Observe Phoenix')
        execute_normal(op, 'Check Confirm Phoenix return after Eye of the Storm')
        time.sleep(0.51)
        observe_ready_hud(trace, 1, special=(0, 0, 0), gauges={**gauges, '维琳娜-风华': 0})
        execute_normal(op, 'Confirm Phoenix return after Eye of the Storm')
        assert service.get_state_recorder('自定义-Phoenix revisited').last_record_time > 0

        # From Phoenix, stocked Remielle is the far reserve and starts a two-hop route.
        route_gauges = {
            '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0,
            '维琳娜-风华': 0, '菲欧妮-燔焰': 0,
        }
        observe_ready_hud(trace, 1, special=(0, 0, 0), gauges=route_gauges)
        execute_normal(op, 'Check Request Velina after depletion')
        execute_normal(op, 'Route to Remielle via Velina (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions.count(switch_pos) == 1
        assert service.get_state_recorder('自定义-Route Remielle via Velina').last_record_time > 0
        assert service.get_state_recorder('自定义-Ready reserve route active').last_record_time > 0

        # A real stocked-Remielle assist preempts the route without any seeded custom flags.
        observe_ready_hud(trace, 2, special=(0, 0, 0), gauges=route_gauges)
        emit_assist(TEAM[0])
        assert match(op, 'Accept a stocked Remielle entry assist', ASSIST).run_async().result(timeout=3)
        assert pipe.positions[-1] == ASSIST_POINT.tuple()
        assert pipe.positions.count(switch_pos) == 1
        assert service.get_state_recorder('自定义-Route Remielle via Velina').last_record_time == 0
        assert service.get_state_recorder('自定义-Ready reserve route active').last_record_time == 0
    finally:
        op.dispose()


def test_ready_reserve_controller_success_rejects_queued_frame_during_input(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve queued input frame')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        team = trace.battle.agent_context.team_info
        context = trace.battle.agent_context
        queued_at = 0.0
        original_click = pc_controller_base.PcControllerBase.click

        def controller_success_click(
            controller: pc_controller_base.PcControllerBase, pos: Point, press_time: float, pc_alt: bool
        ) -> bool:
            nonlocal queued_at
            if pos == trace.controller.TOUCH_BUTTON_POS['switch_next']:
                queued_at = time.time()
                time.sleep(0.002)
                return True
            return original_click(controller, pos, press_time, pc_alt)

        monkeypatch.setattr(pc_controller_base.PcControllerBase, 'click', controller_success_click)
        before_execute = time.time()
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        assert before_execute < queued_at < time.time()
        assert queued_at <= team.last_touch_at
        assert observed_hud_record(trace).last_record_time == 0

        ordered_names = TEAM[1:] + TEAM[:1]
        valid = [(AGENTS[name], None) for name in ordered_names]
        assert not team.update_agent_list(valid, [0] * 3, [0, 1, 0], [0] * 3, queued_at)
        assert context._get_agent_state_records(queued_at) == []
        assert observed_hud_record(trace).last_record_time == 0
        assert op.normal_scene.match_execution(time.time()) is None
    finally:
        op.dispose()


def test_ready_reserve_partial_roster_clears_cached_reserve_slots(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve partial roster')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 1, special=(0, 1, 0), gauges=gauges)
        service = trace.battle.state_record_service
        assert service.get_state_recorder('后台-1-维琳娜').last_record_time > 0
        team = trace.battle.agent_context.team_info
        team.request_check_all_agents()

        fresh = time.time()
        assert team.update_agent_list([(AGENTS[TEAM[1]], None)], [0], [1], [0], fresh)
        records = trace.battle.agent_context._get_agent_state_records(fresh)
        service.batch_update_states(records)
        assert observed_hud_record(trace).last_record_time == 0
        assert service.get_state_recorder('后台-1-维琳娜').last_record_time == 0
        assert service.get_state_recorder('后台-维琳娜').last_record_time == 0
        assert op.normal_scene.match_execution(time.time()) is None
    finally:
        op.dispose()


def test_ready_reserve_explicit_shift_and_reverse_assist_vs_cyclic_next(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve shift reverse assist')
    service = trace.battle.state_record_service
    switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()

    def gauges(**updates: int) -> dict[str, int]:
        values = {
            '蕾米埃尔-虚曜': 0,
            '蕾米埃尔-浮晖': 0,
            '菲欧妮-燔焰': 0,
            '菲欧妮-升变': 0,
            '维琳娜-风华': 0,
        }
        values.update(updates)
        return values

    def emit_assist(target: str) -> None:
        offer_at = time.time()
        assert trace.battle._playcover_prompts.observe(PromptSample(
            offer_at,
            service.started_at,
            ((PromptAction.ASSIST, PromptTarget(target, ASSIST_POINT)),),
            WINDOW,
        ))
        service.batch_update_states([
            StateRecord(ASSIST, offer_at),
            StateRecord(f'快速支援-{target}', offer_at),
        ])

    try:
        # A confirmed Shift obligation beats the otherwise valid two-hop Velina route.
        observe_ready_hud(
            trace, 0, special=(0, 0, 1),
            gauges=gauges(**{'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 95}),
        )
        execute_normal(op, 'Check Shift after refill')
        time.sleep(0.51)
        observe_ready_hud(
            trace, 0, special=(0, 0, 1),
            gauges=gauges(**{'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 95}),
        )
        execute_normal(op, 'Shift after refill')
        assert pipe.positions.count(switch_pos) == 0
        observe_ready_hud(
            trace, 0, special=(0, 0, 1),
            gauges=gauges(**{'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 95}),
        )
        execute_normal(op, 'Request Phoenix')
        assert pipe.positions.count(switch_pos) == 1

        # Move through Phoenix once, then arrive on Velina for the protected fan hold.
        phoenix_seen = observe_ready_hud(
            trace, 1, special=(0, 1, 0), gauges=gauges(),
        )
        trace.battle.confirm_playcover_prompt(TEAM[1], phoenix_seen)
        execute_normal(op, 'Observe Phoenix')
        execute_normal_one_of(op, ('Request Velina for setup', 'Route to ready Velina in slot 1'))
        observe_ready_hud(trace, 2, special=(1, 0, 0), gauges=gauges())
        execute_normal(op, 'Settle after entry')
        observe_ready_hud(
            trace, 2, special=(1, 0, 1),
            gauges=gauges(**{'维琳娜-风华': 100}),
        )

        # Block the real fan press while its own Hold marker is active.
        original_write = pipe.write
        hold_entered = Event()
        release_hold = Event()
        blocked_press = False

        def blocking_write(line: str) -> int:
            nonlocal blocked_press
            written = original_write(line)
            if line.strip() == 'press 1 0' and not blocked_press:
                blocked_press = True
                hold_entered.set()
                release_hold.wait(2)
            return written

        pipe.write = blocking_write
        info = op.normal_scene.match_execution(time.time())
        assert info is not None and 'Eye of the Storm' in info.expr_display
        fan_run = OperationExecutor(info.op_list, time.time()).run_async()
        try:
            assert hold_entered.wait(2)
            assert service.get_state_recorder(HOLD_IN_PROGRESS).last_record_time > 0
            assert_dodge_does_not_match(op, write_flash(op, DODGE_YELLOW, age=0))
            assert_dodge_does_not_match(op, write_flash(op, DODGE_RED, age=0))
            during_hold = op.normal_scene.match_execution(time.time())
            if during_hold is not None:
                assert all(
                    getattr(step, 'op_name', None) != Battle.BTN_SWITCH_NEXT.value
                    for step in during_hold.op_list
                )
        finally:
            release_hold.set()
            pipe.write = original_write
        assert fan_run.result(timeout=3)

        # The reverse assist reaches Phoenix directly: one prompt click and no cyclic Next.
        observe_ready_hud(trace, 2, special=(0, 0, 0), gauges=gauges())
        switches_before_assist = pipe.positions.count(switch_pos)
        assists_before = pipe.positions.count(ASSIST_POINT.tuple())
        emit_assist(TEAM[1])
        assert match(op, 'Return to Phoenix on the reverse assist', ASSIST).run_async().result(timeout=3)
        assert pipe.positions.count(ASSIST_POINT.tuple()) == assists_before + 1
        assert pipe.positions.count(switch_pos) == switches_before_assist

        phoenix_seen = observe_ready_hud(trace, 1, special=(0, 0, 0), gauges=gauges())
        trace.battle.confirm_playcover_prompt(TEAM[1], phoenix_seen)
        assert [
            info.agent.agent_id for info in trace.battle.agent_context.team_info.agent_list
        ] == ['phoenix', 'velina', 'remielle']
        execute_normal(op, 'Check Confirm Phoenix return after Eye of the Storm')
        time.sleep(0.51)
        observe_ready_hud(trace, 1, special=(0, 0, 0), gauges=gauges())
        execute_normal(op, 'Confirm Phoenix return after Eye of the Storm')

        # With no explicit depletion handoff, the direct Slot-1 ready route is the one-hop contrast.
        observe_ready_hud(
            trace, 1, special=(0, 1, 0),
            gauges=gauges(**{'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0}),
        )
        switches_before_direct = pipe.positions.count(switch_pos)
        execute_normal(op, 'Route to ready Velina in slot 1')
        assert pipe.positions.count(switch_pos) == switches_before_direct + 1
        observe_ready_hud(trace, 2, special=(0, 0, 0), gauges=gauges())
        execute_normal(op, 'Settle after entry')

        # Without an assist offer, the same Phoenix target needs the cyclic two-hop pair.
        time.sleep(0.46)
        observe_ready_hud(
            trace, 2, special=(0, 0, 1),
            gauges=gauges(**{'菲欧妮-升变': 0}),
        )
        switches_before_two_hop = pipe.positions.count(switch_pos)
        assists_before_two_hop = pipe.positions.count(ASSIST_POINT.tuple())
        execute_normal(op, 'Route to Phoenix via Remielle (hop 1)')
        observe_ready_hud(
            trace, 0, special=(0, 1, 0),
            gauges=gauges(**{'菲欧妮-升变': 0}),
        )
        execute_normal(op, 'Continue route via Remielle to Phoenix (hop 2)')
        assert pipe.positions.count(switch_pos) == switches_before_two_hop + 2
        assert pipe.positions.count(ASSIST_POINT.tuple()) == assists_before_two_hop
    finally:
        op.dispose()


def test_ready_reserve_expired_origin_intent_cancels_and_fresh_frame_recovers(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve expired origin')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions.count(switch_pos) == 1
        service = trace.battle.state_record_service
        expired_at = time.time() - 3.1
        service.get_state_recorder('自定义-Route Velina via Phoenix').last_record_time = expired_at
        service.get_state_recorder('自定义-Ready reserve route active').last_record_time = expired_at

        # The origin frame returns only after the request expired; it cannot hop or re-route.
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Cancel unaccepted route from Remielle to Velina via Phoenix')
        same_frame = op.normal_scene.match_execution(time.time())
        assert same_frame is not None and 'Basic attack while nothing else applies' in same_frame.expr_display
        execute_info(same_frame)
        assert pipe.positions.count(switch_pos) == 1

        # Once cancellation and the stale frame age out, an independent ready target can recover.
        time.sleep(0.55)
        observe_ready_hud(trace, 0, special=(0, 1, 0), gauges=gauges)
        execute_normal(op, 'Route to ready Phoenix in slot 1')
        assert pipe.positions.count(switch_pos) == 2
    finally:
        op.dispose()


def test_ready_reserve_operator_roster_scopes_full_observation_for_small_teams(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, _pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve small roster')
    service = trace.battle.state_record_service
    context = trace.battle.agent_context

    def publish(agents: list[tuple[object, None]]) -> None:
        when = time.time()
        assert context.team_info.update_agent_list(
            agents, [0] * len(agents), [0] * len(agents), [0] * len(agents), when
        )
        service.batch_update_states(context._get_agent_state_records(when))

    try:
        op.team_list = [['蕾米埃尔', '菲欧妮']]
        context.init_battle_agent_context()
        publish([(AGENTS[TEAM[1]], None)])
        assert observed_hud_record(trace).last_record_time <= 0
        publish([(AGENTS[TEAM[0]], None), (AGENTS[TEAM[1]], None)])
        assert observed_hud_record(trace).last_record_time > 0

        op.team_list = [['蕾米埃尔']]
        context.init_battle_agent_context()
        publish([(AGENTS[TEAM[0]], None)])
        assert observed_hud_record(trace).last_record_time > 0
    finally:
        op.dispose()


def test_ready_reserve_cancellation_survives_observe_on_same_frame(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve observe cancellation')
    try:
        gauges = {'蕾米埃尔-虚曜': 0, '蕾米埃尔-浮晖': 0, '维琳娜-风华': 0, '菲欧妮-燔焰': 0}
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()

        team = trace.battle.agent_context.team_info
        when = time.time()
        while when <= team.last_touch_at:
            time.sleep(0.0005)
            when = time.time()
        agents = [(AGENTS[name], None) for name in (TEAM[1], TEAM[0], TEAM[2])]
        assert team.update_agent_list(agents, [0] * 3, [0, 0, 1], [0] * 3, when)
        records = trace.battle.agent_context._get_agent_state_records(when)
        wrong_gauges = {**gauges, '蕾米埃尔-虚曜': 1, '蕾米埃尔-浮晖': 0}
        records.extend(StateRecord(state, when, value) for state, value in wrong_gauges.items())
        trace.battle.state_record_service.batch_update_states(records)

        execute_normal(op, 'Cancel stale route via Phoenix to Velina')
        execute_normal(op, 'Observe Phoenix')
        same_frame = op.normal_scene.match_execution(time.time())
        assert same_frame is not None and 'Build Pyre with Basic' in same_frame.expr_display
        execute_info(same_frame)
        assert pipe.positions.count(switch_pos) == 1
    finally:
        op.dispose()


def test_ready_reserve_expired_special_cancellation_survives_observe(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, pipe = replay
    op = ready_reserve_operator(trace, monkeypatch, 'Ready reserve observe special cancellation')
    try:
        gauges = ready_reserve_gauge_values()
        observe_ready_hud(trace, 0, special=(0, 0, 1), gauges=gauges)
        execute_normal(op, 'Route to Velina via Phoenix (hop 1)')
        switch_pos = trace.controller.TOUCH_BUTTON_POS['switch_next'].tuple()
        assert pipe.positions == [switch_pos]

        # Use the correct intermediate lineup with Velina ready; expiry alone invalidates the route.
        time.sleep(3.05)
        observe_ready_hud(trace, 1, special=(0, 1, 0), gauges=gauges)
        execute_normal(op, 'Cancel stale route via Phoenix to Velina')
        execute_normal(op, 'Observe Phoenix')

        selections: list[str | None] = []
        for _ in range(3):
            same_frame = op.normal_scene.match_execution(time.time())
            selections.append(same_frame.expr_display if same_frame is not None else None)
            next_writes = 0 if same_frame is None else sum(
                getattr(step, 'op_name', None) == Battle.BTN_SWITCH_NEXT.value
                for step in same_frame.op_list
            )
            assert same_frame is not None and 'Build Pyre with Basic' in same_frame.expr_display, (
                f'selected={selections}, next_writes={next_writes}, positions={pipe.positions}'
            )
            assert pipe.positions == [switch_pos]
    finally:
        op.dispose()
