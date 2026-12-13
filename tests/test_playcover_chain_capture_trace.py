"""Exercise bounded Chain timing diagnostics without acquiring a screen or device."""

from __future__ import annotations

from threading import Event
from time import perf_counter_ns
from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np
import pytest
from test_combo_playcover_prompts import CHAIN, TEAM, chain_screen, frame
from test_combo_playcover_prompts import replay as replay
from test_combo_playcover_prompts import templates as templates

from one_dragon.base.operation.operation import Operation
from zzz_od.application.battle_assistant.auto_battle.auto_battle_app import (
    AutoBattleApp,
)
from zzz_od.auto_battle import auto_battle_context, playcover_prompts
from zzz_od.auto_battle.playcover_prompts import PlayCoverCaptureTiming, PromptAction

if TYPE_CHECKING:
    from test_combo_hid_submission import Pipe
    from test_combo_touch import Trace

    from one_dragon.base.screen.template_loader import TemplateLoader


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
