"""Exercise bounded Chain timing diagnostics without acquiring a screen or device."""

from __future__ import annotations

from threading import Event
from time import perf_counter_ns, time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np
import pytest
from test_combo_playcover_prompts import CHAIN, TEAM, assist_screen, chain_screen, frame
from test_combo_playcover_prompts import automatic as automatic
from test_combo_playcover_prompts import replay as replay
from test_combo_playcover_prompts import templates as templates

from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.operation.operation import Operation
from zzz_od.application.battle_assistant.auto_battle.auto_battle_app import (
    AutoBattleApp,
)
from zzz_od.auto_battle import (
    auto_battle_context,
    auto_battle_custom_context,
    auto_battle_operator,
    playcover_prompts,
)
from zzz_od.auto_battle.atomic_op.state_set import AtomicSetState
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_agent_context import AgentCheckResult, _HudSample
from zzz_od.auto_battle.playcover_prompts import PlayCoverCaptureTiming, PromptAction

if TYPE_CHECKING:
    from test_combo_hid_submission import Pipe
    from test_combo_touch import Trace

    from one_dragon.base.screen.template_loader import TemplateLoader
    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator


@pytest.mark.parametrize('enabled', [False, True])
def test_auto_battle_capture_trace_preserves_round_wait(
    replay: tuple[Trace, Pipe], monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    trace, _ = replay
    if enabled:
        monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    else:
        monkeypatch.delenv('OD_PLAYCOVER_TRACE', raising=False)
    app = AutoBattleApp.__new__(AutoBattleApp)
    app.ctx = SimpleNamespace(
        is_playcover_touch_ui=True, auto_battle_context=trace.battle, controller=trace.controller,
        battle_assistant_config=SimpleNamespace(screenshot_interval=0.02),
    )
    app._current_node = SimpleNamespace(cn='画面识别')
    trace.battle.auto_op = SimpleNamespace(has_targeted_prompts=True)
    screen = np.zeros((1, 1, 3), dtype=np.uint8)
    captured_at = 100.0
    expected_wait = object()
    seen = []

    def capture(app: AutoBattleApp) -> np.ndarray:
        app.last_screenshot_time, app.last_screenshot = captured_at, screen
        return screen

    def inspect_frame(image: np.ndarray, captured: float) -> None:
        assert image is screen and captured == captured_at
        seen.append('analysis')

    def wait(*, wait_round_time: float) -> object:
        assert wait_round_time == 0.02
        seen.append('wait')
        return expected_wait

    monkeypatch.setattr(Operation, 'screenshot', capture)
    monkeypatch.setattr(trace.controller, 'special_capture_trace', lambda _screen: {'backend': 'fixture'})
    monkeypatch.setattr(trace.battle, 'check_battle_state', inspect_frame)
    monkeypatch.setattr(app, 'round_wait', wait)
    assert app.screenshot() is screen
    assert app.check_screen() is expected_wait
    assert seen == ['analysis', 'wait']
    if enabled:
        timing = trace.battle._playcover_capture_frames[0]
        assert timing.captured_at == captured_at
        details = timing.snapshot()
        assert details['captured'] and details['backend'] == 'fixture'
        assert details['min_round_ms'] == 20
        assert details['capture_returned_ms'] <= details['round_wait_start_ms'] <= details['round_wait_end_ms']
    else:
        assert not trace.battle._playcover_capture_frames


@pytest.mark.parametrize('busy', [False, True], ids=['interval', 'lock'])
def test_playcover_capture_trace_records_skipped_team_check(
    replay: tuple[Trace, Pipe], busy: bool,
) -> None:
    trace, _ = replay
    agent_context = trace.battle.agent_context
    captured_at = frame(trace, 2)
    timing = PlayCoverCaptureTiming(captured_at, perf_counter_ns())
    agent_context._last_check_agent_time = captured_at
    agent_context._check_agent_interval = .2
    if busy:
        assert agent_context._check_agent_lock.acquire(blocking=False)
    try:
        agent_context.check_agent_related(np.zeros((1, 1, 3), dtype=np.uint8), captured_at, timing=timing)
    finally:
        if busy:
            agent_context._check_agent_lock.release()
    details = timing.snapshot()
    assert details['agent_result'] == ('lock_busy' if busy else 'interval')
    assert details['agent_start_ms'] <= details['agent_end_ms']
    assert 'agent_publish_done_ms' not in details
    assert agent_context.team_info.observed_at == captured_at


def test_chain_trace_preserves_unpublished_frames_and_logs_after_publication(
    replay: tuple[Trace, Pipe], templates: TemplateLoader, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    battle.ctx.template_loader = templates
    observed_at = frame(trace, 2)
    offered_at = observed_at + .56
    previous = PlayCoverCaptureTiming(observed_at + .27, perf_counter_ns())
    previous.fields['agent_result'] = 'lock_busy'
    previous.fields['round_wait_start_ms'] = previous.fields['round_wait_end_ms'] = .1
    battle.record_playcover_capture(previous)
    for captured_at in (offered_at, offered_at + .22):
        battle.record_playcover_capture(PlayCoverCaptureTiming(captured_at, perf_counter_ns()))

    event = Event()
    chain_logs = []

    def record(name: str, **fields: object) -> None:
        if name != 'chain_capture_timing':
            return
        state = battle.state_record_service.latest_trace_record(CHAIN)
        assert state is not None and not state.is_clear
        chain_logs.append(fields)
        event.set()

    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    monkeypatch.setattr(auto_battle_context, 'trace_playcover', record)
    screen = chain_screen(templates, 'phoenix', 'remielle')
    screen[869:886, 835:1098] = (211, 106, 42)
    battle._observe_playcover_prompts(screen, offered_at, in_battle=False)
    assert event.wait(2)
    battle._observe_playcover_prompts(screen, offered_at + .22, in_battle=False)
    assert len(chain_logs) == 1
    report = chain_logs[0]
    assert report['captured_at'] == offered_at
    captures = report['frames']
    assert captures[0]['agent_result'] == 'lock_busy'
    assert captures[1]['captured_at'] == offered_at
    assert captures[1]['team_observed_at'] == observed_at
    assert captures[1]['chain_start_ms'] <= captures[1]['chain_recognized_ms']
    assert captures[1]['chain_recognized_ms'] <= captures[1]['chain_publish_end_ms']
    assert captures[1]['chain_timer_columns'] == 263
    assert captures[1]['chain_cards_result'] == 'matched_pair'
    assert captures[1]['chain_cards']['left']['target'] == (TEAM[1], (421, 876))
    assert captures[1]['chain_published_targets'] == (('CHAIN_LEFT', TEAM[1]), ('CHAIN_RIGHT', TEAM[0]))
    tracker = battle._playcover_prompts
    assert tracker.sample.target(PromptAction.CHAIN_LEFT).name == TEAM[1]
    assert battle.agent_context.team_info.observed_at == observed_at
    assert not tracker.consumed and tracker.pending is None and not pipe.writes


@pytest.mark.parametrize('case', ['no_team', 'short_timer', 'left_missing', 'right_missing', 'duplicate', 'not_reserve'])
def test_chain_trace_identifies_the_existing_rejection_without_more_matches(
    replay: tuple[Trace, Pipe], templates: TemplateLoader, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    battle.ctx.template_loader = templates
    if case != 'no_team':
        captured_at = frame(trace, 2)
    else:
        battle.agent_context.init_battle_agent_context()
        captured_at = 1.0
    screen = chain_screen(
        templates, 'velina' if case == 'not_reserve' else 'phoenix', 'phoenix' if case == 'duplicate' else 'remielle',
    )
    columns = 249 if case == 'short_timer' else 263
    screen[869:886, 813:813 + columns] = (211, 106, 42)
    if case == 'left_missing':
        screen[:, :780] = 0
    elif case == 'right_missing':
        screen[:, 1150:] = 0

    checks = 0
    matcher = playcover_prompts.cv2_utils.match_template

    def count(*args: object, **kwargs: object) -> object:
        nonlocal checks
        checks += 1
        return matcher(*args, **kwargs)

    monkeypatch.setattr(playcover_prompts.cv2_utils, 'match_template', count)
    results = []
    samples = []
    for index, enabled in enumerate((False, True), start=1):
        stamp = captured_at + 0.1 * index
        timing = PlayCoverCaptureTiming(stamp, perf_counter_ns())
        timing.mark('capture_returned_ms')
        battle.record_playcover_capture(timing)
        if enabled:
            monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
        else:
            monkeypatch.delenv('OD_PLAYCOVER_TRACE', raising=False)
        before = checks
        battle._observe_playcover_prompts(screen, stamp, in_battle=False)
        results.append(checks - before)
        samples.append(tuple(
            (action, target.name, target.point.tuple()) for action, target in battle._playcover_prompts.sample.targets
        ))
        if not enabled:
            assert set(timing.fields) == {'capture_returned_ms'}

    assert results[0] == results[1]
    assert samples[0] == samples[1]
    assert not pipe.writes
    data = timing.fields
    if case == 'no_team':
        assert data['chain_timer_result'] == 'skipped_no_reserve_team'
        assert 'chain_cards' not in data and checks == 0
    elif case == 'short_timer':
        assert data['chain_timer_result'] == 'insufficient_fill' and data['chain_timer_columns'] == 249
        assert 'chain_cards' not in data and checks == 0
    else:
        assert data['chain_timer_result'] == 'ready' and data['chain_timer_columns'] == 263
        if case == 'left_missing':
            assert data['chain_cards_result'] == 'left_rejected'
            assert data['chain_cards']['left']['result'] == 'no_filtered_score'
            assert data['chain_cards']['right'] == {'result': 'skipped'}
        elif case == 'right_missing':
            assert data['chain_cards_result'] == 'right_rejected'
            assert data['chain_cards']['left']['result'] == 'matched'
            assert data['chain_cards']['left']['scores'][0][0] == TEAM[1]
        elif case == 'duplicate':
            assert data['chain_cards_result'] == 'duplicate_target'
        else:
            assert data['chain_cards_result'] == 'matched_pair'
            assert data['chain_non_reserves'] == (('CHAIN_LEFT', TEAM[2]),)
            assert data['chain_published_targets'] == (('CHAIN_RIGHT', TEAM[0]),)


@pytest.mark.parametrize('enabled', [False, True])
def test_assist_trace_keeps_classification_and_publication_on_one_capture(
    replay: tuple[Trace, Pipe], templates: TemplateLoader, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    battle.ctx.template_loader = templates
    captured_at = frame(trace, 2) + 0.2
    timing = PlayCoverCaptureTiming(captured_at, perf_counter_ns())
    battle.record_playcover_capture(timing)
    for stage in ('capture_returned_ms', 'battle_classified_ms', 'agent_end_ms'):
        timing.mark(stage)
    expected = Event()
    logs = []

    def on_trace(name: str, **fields: object) -> None:
        if name == 'assist_capture_timing':
            logs.append(fields)
            expected.set()

    monkeypatch.setenv('OD_PLAYCOVER_TRACE', str(int(enabled)))
    monkeypatch.setattr(auto_battle_context, 'trace_playcover', on_trace)
    monkeypatch.setattr(battle, '_refresh_playcover_assist_hud', lambda *_: True)
    for stamp in (captured_at, captured_at + 0.2):
        if stamp > captured_at:
            battle.record_playcover_capture(PlayCoverCaptureTiming(stamp, perf_counter_ns()))
        battle._observe_playcover_prompts(assist_screen(templates), stamp, in_battle=True,
                                         assist_check=AgentCheckResult.INTERVAL, still_current=lambda: True)
    assert battle._playcover_prompts.sample.target(PromptAction.ASSIST).name == TEAM[1]
    if enabled:
        assert expected.wait(2)
        assert len(logs) == 1
        details = logs[0]['capture']
        assert logs[0]['captured_at'] == details['captured_at'] == captured_at
        ordered = (
            'capture_returned_ms', 'battle_classified_ms', 'agent_end_ms', 'assist_start_ms',
            'assist_recognized_ms', 'assist_viewport_checked_ms', 'assist_viewport_done_ms',
            'assist_publish_start_ms', 'assist_publish_end_ms',
        )
        values = [details[key] for key in ordered]
        assert values == sorted(values)
        assert details['assist_published_targets'] == (('ASSIST', TEAM[1]),)
        assert details['assist_observed_at'] <= details['assist_published_at']
    else:
        assert len(timing.fields) == 3 and not logs
    assert not pipe.writes


@pytest.mark.parametrize('interrupt', [False, True])
def test_shift_trace_marks_actual_flags_and_never_infers_return_from_cancellation(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, monkeypatch: pytest.MonkeyPatch, interrupt: bool,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    service = battle.state_record_service
    service.started_at = time() - 10
    attempted, returned = '自定义-Shift attempted', '自定义-Shift input returned'
    logs = []
    waiting = Event()
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    monkeypatch.setattr(
        auto_battle_custom_context, 'trace_playcover', lambda name, **fields: logs.append((name, fields)),
    )
    wait = AtomicWait(OperationDef({'op_name': '等待秒数', 'seconds': 2 if interrupt else 0}))
    execute_wait = wait.execute

    def execute() -> None:
        waiting.set()
        execute_wait()

    monkeypatch.setattr(wait, 'execute', execute)
    operation = OperationExecutor([
        AtomicSetState(battle.custom_context, OperationDef({'op_name': '设置状态', 'state': attempted})), wait,
        AtomicSetState(battle.custom_context, OperationDef({'op_name': '设置状态', 'state': returned})),
    ], time())
    task = operation.run_async()
    assert waiting.wait(2)
    if interrupt:
        assert operation.stop() is False
    assert task.result(3) is (not interrupt)
    seen = [(fields['state'], fields['change']) for name, fields in logs if name == 'shift_state']
    assert seen == [(attempted, 'set')] + ([] if interrupt else [(returned, 'set')])
    assert logs[0][1]['published_at'] >= logs[0][1]['state_at'] > service.started_at
    battle.custom_context.clear_state([attempted])
    assert logs[-1][1]['change'] == 'clear' and logs[-1][1]['state_at'] is None
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '0')
    battle.custom_context.set_state([returned], 0, 0, 0, 0)
    assert logs[-1][1]['change'] == 'clear'
    assert not pipe.writes


def test_chain_recovery_trace_bounds_no_match_and_marks_first_accepted_hud(
    replay: tuple[Trace, Pipe], templates: TemplateLoader, automatic: AutoBattleOperator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, pipe = replay
    battle = trace.battle
    battle.ctx.template_loader = templates
    agent = battle.agent_context
    captured_at = frame(trace)
    slots = ('remielle', 'phoenix', 'velina')
    agent._trace_hud_sample = _HudSample(captured_at, slots, 0, None, None, None, radiance=97)
    service = battle.state_record_service
    service.batch_update_states([
        StateRecord('自定义-Shift attempted', captured_at - 2.3),
        StateRecord('自定义-Shift input returned', captured_at - 0.8),
    ])
    logs = []
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')

    def record(name: str, **data: object) -> None:
        logs.append((name, data))

    monkeypatch.setattr(auto_battle_context, 'trace_playcover', record)
    monkeypatch.setattr(auto_battle_operator, 'trace_playcover', record)
    screen = chain_screen(templates, 'velina', 'phoenix')
    screen[869:886, 813:1076] = (211, 106, 42)
    battle.last_check_in_battle = False
    battle._observe_playcover_prompts(screen, captured_at + 0.1, in_battle=False)
    for stamp in (captured_at + 0.2, captured_at + 0.3):
        assert automatic._match_scene(automatic.normal_scene, stamp) == (None, False)

    empty = np.zeros_like(screen)
    expired_at = captured_at + 0.8
    timing = PlayCoverCaptureTiming(expired_at, perf_counter_ns())
    battle.record_playcover_capture(timing)
    battle._observe_playcover_prompts(empty, expired_at, in_battle=False)
    assert not battle._playcover_prompts.sample.targets
    assert battle._playcover_prompts.chain_recovery_trace.hud_returned is False

    battle.last_check_in_battle = True
    check = captured_at + 1.2
    agent.team_info.observed_at = check
    agent._trace_hud_sample = _HudSample(check, slots, 0, None, None, None, radiance=97)
    service.batch_update_states([
        *agent._get_agent_state_records(check), StateRecord('蕾米埃尔-虚曜', check, 0),
        StateRecord('蕾米埃尔-浮晖', check, 97),
    ])
    battle._observe_playcover_prompts(empty, check, in_battle=True)
    for stamp in (check + 0.1, check + 0.2):
        assert automatic._match_scene(automatic.normal_scene, stamp)[0] is None

    misses = [log for name, log in logs if name == 'remielle_recovery_miss']
    assert [log['reason'] for log in misses] == ['outside_battle', 'no_match']
    assert misses[1]['conditions']['Request Phoenix'] is False
    assert misses[1]['states_value_age_ms']['蕾米埃尔-浮晖'] == (97, 100)
    resumed, = [log for name, log in logs if name == 'chain_hud_resumed']
    assert resumed['team_observed_at'] == resumed['captured_at'] == check and resumed['radiance'] == 97
    cleared, = [log for name, log in logs if name == 'chain_offer_cleared']
    assert cleared['timer'] == 'insufficient_fill'
    assert cleared['offer_expires_at'] == pytest.approx(captured_at + 0.75)
    assert not pipe.writes
