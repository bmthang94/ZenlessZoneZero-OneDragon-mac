"""No live window, screen or input calls. Exercise the complete PC capture path."""

from __future__ import annotations

import sys
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, local
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import numpy as np
import pytest
from test_combo_playcover_prompts import TEAM, WINDOW, frame
from test_combo_playcover_prompts import replay as replay
from test_playcover_capture_regressions import mac_capture as mac_capture

from one_dragon.base.controller.pc_controller_base import PcControllerBase
from one_dragon.base.controller.pc_screenshot import (
    mac_capture_profile,
    pc_screenshot_controller,
    pil_screencapper,
)
from one_dragon.base.geometry.point import Point
from one_dragon.base.geometry.rectangle import Rect
from zzz_od.application.battle_assistant.auto_battle.auto_battle_app import (
    AutoBattleApp,
)
from zzz_od.auto_battle import auto_battle_context
from zzz_od.auto_battle.playcover_prompts import PromptAction, PromptTarget
from zzz_od.controller.zzz_pc_controller import ZPcController

if TYPE_CHECKING:
    from collections.abc import Iterator

    from test_combo_hid_submission import Pipe
    from test_combo_touch import Trace
    from test_playcover_capture_regressions import CaptureHarness

    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

pytestmark = pytest.mark.skipif(sys.platform != 'darwin', reason='macOS capture path')


@pytest.fixture
def capture_path(mac_capture: CaptureHarness, monkeypatch: pytest.MonkeyPatch) -> tuple[PcControllerBase, local]:
    from one_dragon.base.controller import mac_game_window as mac

    monkeypatch.setattr(pc_screenshot_controller, 'gt', lambda message, model: message)
    state = local()
    calls = []
    state.scale = 1

    def spend(name: str, ms: int, result: object) -> object:
        calls.append(name)
        state.now = getattr(state, 'now', 0) + state.scale * ms * 1_000_000
        return result

    def windows(*_: int) -> object:
        if getattr(state, 'error', False):
            raise ValueError('window service failed')
        spend('quartz', 2, None)

        def entries() -> Iterator[dict]:
            spend('bridge', 1, None)
            if not getattr(state, 'missing', False):
                yield {
                    'number': 42,
                    'pid': 7,
                    'bounds': {'X': 100, 'Y': 200, 'Width': 100, 'Height': 100},
                }

        return entries()

    monkeypatch.setattr(
        mac,
        'Quartz',
        SimpleNamespace(
            CGWindowListCopyWindowInfo=windows,
            kCGWindowListOptionOnScreenOnly=1,
            kCGWindowListExcludeDesktopElements=2,
            kCGNullWindowID=0,
            kCGWindowNumber='number',
            kCGWindowOwnerPID='pid',
            kCGWindowBounds='bounds',
        ),
    )
    window = mac.MacPcGameWindow()
    window._win = mac.MacGameWindowHandle(42, 7, '')
    window._window_id = 42
    ax = SimpleNamespace(AXUIElementCreateApplication=lambda _: spend('ax', 3, 'app'))
    monkeypatch.setattr(mac, 'AS', ax)
    attrs = {'AXWindows': ['window'], 'AXChildren': ['group'], 'AXRole': 'AXGroup'}
    monkeypatch.setattr(window, '_ax_attribute', lambda _, key: attrs[key])
    monkeypatch.setattr(window, '_ax_rect', lambda item: (
        mac_capture.window.window_rect if item == 'window' else mac_capture.viewport
    ))
    monkeypatch.setattr(
        pc_screenshot_controller,
        'Quartz',
        SimpleNamespace(
            CGPreflightScreenCaptureAccess=lambda: spend('permission', 5, not getattr(state, 'denied', False)),
        ),
    )
    monkeypatch.setattr(pil_screencapper.Quartz, 'CGImageGetWidth', lambda _: spend('metadata', 7, 200))
    resize = pc_screenshot_controller.cv2.resize
    monkeypatch.setattr(
        pc_screenshot_controller.cv2,
        'resize',
        lambda *args: spend('resize', 11, resize(*args)),
    )
    monkeypatch.setattr(mac_capture.capture, 'game_win', window)
    controller = PcControllerBase.__new__(PcControllerBase)
    controller.game_win = window
    backend = controller.screenshot_controller = pc_screenshot_controller.PcScreenshotController(window, 100, 90)
    backend.active_strategy_name = next(iter(backend.strategies))
    backend.strategies[backend.active_strategy_name] = mac_capture.capture
    state.calls = calls
    monkeypatch.setattr(mac_capture_profile, 'perf_counter_ns', lambda: getattr(state, 'now', 0))
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    return controller, state


def test_same_frame_durations_and_disabled_parity(
    capture_path: tuple[PcControllerBase, local],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, state = capture_path
    take = controller.screenshot_controller.take_mac_capture_trace
    screen = controller.get_screenshot()
    details = take()
    assert screen.shape == (90, 100, 3) and np.all(screen == 7)
    assert take() is None and details['backend'] == 'screen_capture_kit'
    assert details['capture_profile_ms'] == {
        'quartz': [2] * 6,
        'bridge': [1] * 6,
        'ax_bounds': [3] * 3,
        'permission': [5],
        'pre_capture': [23],
        'post_validate': [9],
        'metadata': [7],
        'resize': [11],
    }
    for key in ('capture_lock_wait_ms', 'screen_capture_kit_ms', 'rgb_conversion_ms'):
        assert details[key] >= 0
    # The existing image metadata query is already trace-only.
    calls = ['quartz', 'bridge', 'permission', 'quartz', 'bridge', 'ax']
    calls += ['quartz', 'bridge', 'quartz', 'bridge', 'ax'] * 2
    assert state.calls == [*calls, 'metadata', 'resize']
    state.calls.clear()
    monkeypatch.delenv('OD_PLAYCOVER_TRACE')
    clock = Mock(side_effect=AssertionError('profiling disabled'))
    monkeypatch.setattr(mac_capture_profile, 'perf_counter_ns', clock)
    assert np.array_equal(screen, controller.get_screenshot())
    assert take() is None and state.calls == [*calls, 'resize']
    clock.assert_not_called()


def test_fallback_and_next_capture_do_not_reuse_previous_fields(
    capture_path: tuple[PcControllerBase, local],
    mac_capture: CaptureHarness,
) -> None:
    controller, state = capture_path
    take = controller.screenshot_controller.take_mac_capture_trace
    assert controller.get_screenshot() is not None
    first = take()['capture_profile_ms']
    state.scale = 2
    mac_capture.capability.return_value = None
    assert controller.get_screenshot() is not None
    fallback = take()
    assert fallback['backend'] == 'screencapture_png'
    assert 'screen_capture_kit_ms' not in fallback and 'rgb_conversion_ms' not in fallback
    assert fallback['capture_profile_ms']['post_validate'] == [18, 18]
    assert first['post_validate'] == [9]
    assert first['permission'] == [5] and fallback['capture_profile_ms']['permission'] == [10]


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('fault', ['denied', 'missing', 'error', 'resize', 'moved'])
def test_failure_cannot_expose_unconsumed_frame(
    capture_path: tuple[PcControllerBase, local],
    mac_capture: CaptureHarness,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    enabled: bool,
) -> None:
    controller, state = capture_path
    assert controller.get_screenshot() is not None
    if not enabled:
        monkeypatch.delenv('OD_PLAYCOVER_TRACE')
    if fault in ('missing', 'error'):
        setattr(state, fault, True)
        with pytest.raises(RuntimeError if fault == 'missing' else ValueError):
            controller.get_screenshot()
    else:
        if fault == 'resize':
            monkeypatch.setattr(pc_screenshot_controller.cv2, 'resize', Mock(side_effect=ValueError))
        elif fault == 'moved':
            mac_capture.convert.side_effect = lambda *_: (
                setattr(mac_capture, 'viewport', Rect(100, 230, 200, 300)) or np.zeros((2, 2, 3))
            )
        else:
            state.denied = True
        assert controller.get_screenshot() is None
    assert controller.screenshot_controller.take_mac_capture_trace() is None


def test_concurrent_frames_do_not_share_timings(
    capture_path: tuple[PcControllerBase, local],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, state = capture_path
    barrier = Barrier(2, timeout=3)
    quartz = pc_screenshot_controller.Quartz
    check = quartz.CGPreflightScreenCaptureAccess

    def permission() -> bool:
        barrier.wait()
        return check()

    def capture(scale: int) -> list[float]:
        state.scale = scale
        assert controller.get_screenshot() is not None
        barrier.wait()
        return controller.screenshot_controller.take_mac_capture_trace()['capture_profile_ms']['quartz']

    monkeypatch.setattr(quartz, 'CGPreflightScreenCaptureAccess', permission)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(capture, (1, 2))) == [[2] * 6, [4] * 6]


def _profile_game(controller: PcControllerBase) -> ZPcController:
    game = ZPcController.__new__(ZPcController)
    game.game_win = controller.game_win
    game.screenshot_controller = controller.screenshot_controller
    game.screenshot_method = 'auto'
    game.max_screenshot_cnt = 0
    game.touch_ui_enabled = True
    game._special_capture_traces = deque(maxlen=8)
    game._combat_capture_viewports = deque(maxlen=8)
    return game


def test_profile_follows_only_the_matching_masked_frame(capture_path: tuple[PcControllerBase, local]) -> None:
    controller, state = capture_path
    game = _profile_game(controller)
    _, first = game.screenshot()
    state.scale = 2
    _, second = game.screenshot()
    assert game.special_capture_trace(first)['capture_profile_ms']['permission'] == [5]
    assert game.special_capture_trace(second)['capture_profile_ms']['permission'] == [10]
    assert game.special_capture_trace(second.copy()) is None


def _profile_app(game: ZPcController, battle: AutoBattleContext) -> AutoBattleApp:
    app = AutoBattleApp.__new__(AutoBattleApp)
    app.ctx = SimpleNamespace(is_playcover_touch_ui=True, auto_battle_context=battle, controller=game)
    app._current_node = SimpleNamespace(cn='画面识别')
    return app


@pytest.mark.parametrize('enabled', [False, True])
def test_chain_and_assist_logs_keep_only_their_capture_profile(
    capture_path: tuple[PcControllerBase, local], replay: tuple[Trace, Pipe],
    monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    controller, state = capture_path
    trace, pipe = replay
    battle = trace.battle
    game = _profile_game(controller)
    battle.ctx.controller = game
    battle.ctx.template_loader = None
    battle.auto_op = SimpleNamespace(has_targeted_prompts=True)
    monkeypatch.setattr(game, 'combat_prompt_viewport', lambda _: WINDOW)
    frame(trace, 2)
    app = _profile_app(game, battle)
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', str(int(enabled)))

    observed = {}
    ready = Event()

    def collect(name: str, **fields: object) -> None:
        if name in ('chain_capture_timing', 'assist_capture_timing'):
            observed[name] = fields
            if len(observed) == 2:
                ready.set()

    monkeypatch.setattr(auto_battle_context, 'trace_playcover', collect)
    monkeypatch.setattr(auto_battle_context, 'playcover_chain_time_available', lambda _, **__: True)
    monkeypatch.setattr(
        auto_battle_context, 'recognize_playcover_chain',
        lambda *_, **__: ((PromptAction.CHAIN_RIGHT, PromptTarget(TEAM[1], Point(1499, 876))),),
    )
    monkeypatch.setattr(
        auto_battle_context, 'recognize_playcover_assist',
        lambda *_: ((PromptAction.ASSIST, PromptTarget(TEAM[1], Point(1720, 709))),),
    )
    chain_screen = app.screenshot()
    chain_at = app.last_screenshot_time
    battle._observe_playcover_prompts(chain_screen, chain_at, in_battle=False)

    state.scale = 2
    assist_screen = app.screenshot()
    assist_at = app.last_screenshot_time
    battle._observe_playcover_prompts(assist_screen, assist_at, in_battle=True)
    assert battle._playcover_prompts.sample.target(PromptAction.ASSIST).name == TEAM[1]

    state.denied = True
    assert app.screenshot() is None
    if enabled:
        assert ready.wait(2)
        chain_frame = observed['chain_capture_timing']['frames'][-1]
        assist_frame = observed['assist_capture_timing']['capture']
        failed_frame = battle._playcover_capture_frames[-1].snapshot()
        assert chain_frame['captured_at'] == chain_at
        assert assist_frame['captured_at'] == assist_at > chain_at
        assert chain_frame['capture_profile_ms']['permission'] == [5]
        assert assist_frame['capture_profile_ms']['permission'] == [10]
        assert not failed_frame['captured'] and 'capture_profile_ms' not in failed_frame
        for details in (chain_frame, assist_frame):
            assert details['backend'] == 'screen_capture_kit'
            assert not {'viewport_pt', 'source_color_space', 'configured_method'} & details.keys()
    else:
        assert app._capture_timing is None and not battle._playcover_capture_frames and not observed
    assert not pipe.writes


def test_parallel_apps_forward_only_each_apps_matching_profile(
    capture_path: tuple[PcControllerBase, local],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, state = capture_path
    game = _profile_game(controller)
    barrier = Barrier(2, timeout=3)
    quartz = pc_screenshot_controller.Quartz
    check = quartz.CGPreflightScreenCaptureAccess
    original_trace = game.special_capture_trace

    def permission() -> bool:
        barrier.wait()
        return check()

    def trace_metadata(screen: np.ndarray) -> dict[str, object] | None:
        barrier.wait()
        return original_trace(screen)

    monkeypatch.setattr(quartz, 'CGPreflightScreenCaptureAccess', permission)
    monkeypatch.setattr(game, 'special_capture_trace', trace_metadata)

    def capture(scale: int) -> list[float]:
        state.scale = scale
        captures = []
        app = _profile_app(game, SimpleNamespace(
            auto_op=SimpleNamespace(has_targeted_prompts=True), record_playcover_capture=captures.append,
            state_record_service=SimpleNamespace(started_at=0), _chain_frame_capture=None,
        ))
        assert app.screenshot() is not None
        assert captures[0].captured_at == app.last_screenshot_time
        return captures[0].fields['capture_profile_ms']['permission']

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(capture, (1, 2))) == [[5], [10]]
