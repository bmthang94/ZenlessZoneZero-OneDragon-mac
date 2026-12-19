from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import numpy as np
import pytest

from one_dragon.base.controller.pc_screenshot import pil_screencapper
from one_dragon.base.controller.pc_screenshot.pil_screencapper import PilScreencapper
from one_dragon.base.geometry.rectangle import Rect


@dataclass
class CaptureHarness:
    capture: PilScreencapper
    window: Mock
    viewport: Rect
    capability: Mock
    native: Mock
    convert: Mock
    cli: Mock
    quartz: Mock
    clock: Mock


@pytest.fixture
def mac_capture(monkeypatch: pytest.MonkeyPatch) -> CaptureHarness:
    outer = Rect(100, 200, 200, 300)
    viewport = Rect(100, 210, 200, 300)
    window = Mock(window_rect=outer, win_rect=viewport)
    window.get_hwnd.return_value = 42
    capture = PilScreencapper(window, 1920, 1080)

    backend = MagicMock()
    shareable_window = Mock()
    shareable_window.windowID.return_value = 42
    content = Mock()
    content.windows.return_value = [shareable_window]
    get_content = backend.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_
    get_content.side_effect = lambda _desktop, _onscreen, complete: complete(content, None)
    capture_filter = backend.SCContentFilter.alloc.return_value.initWithDesktopIndependentWindow_.return_value
    capture_filter.pointPixelScale.return_value = 2
    native = backend.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_
    native.side_effect = lambda _filter, _config, complete: complete(object(), None)
    capability = Mock(return_value=object())
    convert = Mock(return_value=np.full((180, 200, 3), 7, dtype=np.uint8))
    cli = Mock(return_value=SimpleNamespace(returncode=0))
    quartz = Mock(return_value=object())
    clock = Mock(return_value=100.0)

    monkeypatch.setattr(pil_screencapper, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(pil_screencapper, 'time', SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(pil_screencapper, 'AppKit', SimpleNamespace(NSApp=capability), raising=False)
    monkeypatch.setattr(pil_screencapper, 'ScreenCaptureKit', backend, raising=False)
    monkeypatch.setattr(pil_screencapper, 'Quartz', SimpleNamespace(
        CGWindowListCreateImage=quartz,
        CGImageGetWidth=lambda _image: 200,
        CGImageGetHeight=lambda _image: 200,
        CGImageGetColorSpace=lambda _image: object(),
        CGColorSpaceGetName=lambda _space: 'test-color-space',
        CGRectNull=None,
        kCGWindowListOptionIncludingWindow=0,
        kCGWindowImageBoundsIgnoreFraming=0,
    ), raising=False)
    monkeypatch.setattr(capture, '_mac_image_to_rgb', convert)
    monkeypatch.setattr(pil_screencapper.subprocess, 'run', cli)
    monkeypatch.setattr(pil_screencapper.Path, 'is_file', lambda _path: True)
    bgr = np.full((200, 200, 3), (10, 20, 30), dtype=np.uint8)
    monkeypatch.setattr(pil_screencapper.cv2, 'imread', lambda _path: bgr)
    return CaptureHarness(capture, window, viewport, capability, native, convert, cli, quartz, clock)


@pytest.mark.parametrize('backend', ['screen_capture_kit', 'screencapture_png', 'quartz'])
def test_mac_capture_trace_reports_only_the_backend_that_returned_the_frame(
    mac_capture: CaptureHarness, monkeypatch: pytest.MonkeyPatch, backend: str,
) -> None:
    monkeypatch.delenv('OD_PLAYCOVER_TRACE', raising=False)
    assert mac_capture.capture.capture(mac_capture.viewport) is not None
    assert mac_capture.capture.take_mac_capture_trace() is None
    assert mac_capture.capture.take_mac_capture_viewport() == (42, mac_capture.viewport)
    assert mac_capture.capture.take_mac_capture_viewport() is None

    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    if backend != 'screen_capture_kit':
        mac_capture.capability.return_value = None
    if backend == 'quartz':
        mac_capture.cli.return_value = SimpleNamespace(returncode=1)

    assert mac_capture.capture.capture(mac_capture.viewport) is not None
    assert mac_capture.capture.take_mac_capture_viewport() == (42, mac_capture.viewport)
    trace = mac_capture.capture.take_mac_capture_trace()
    assert trace is not None
    assert trace['backend'] == backend
    assert trace['outer_size_pt'] == (100, 100)
    assert trace['viewport_pt'] == (0, 10, 100, 100)
    assert trace['source_size_px'] == (200, 200)
    assert trace['viewport_px'] == (0, 20, 200, 200)
    if backend == 'screencapture_png':
        assert trace['rgb_conversion'] == 'bgr_to_rgb'
    else:
        assert trace['rgb_conversion'] == 'quartz_srgb'
        assert trace['source_color_space'] == 'test-color-space'
    assert mac_capture.capture.take_mac_capture_trace() is None


@pytest.mark.parametrize('backend', ['screen_capture_kit', 'cli', 'quartz'])
def test_capture_rejects_changed_accessibility_viewport(
    mac_capture: CaptureHarness, monkeypatch: pytest.MonkeyPatch, backend: str,
) -> None:
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1')
    def change_viewport() -> None:
        mac_capture.window.win_rect = Rect(100, 225, 200, 300)

    if backend == 'screen_capture_kit':
        def capture_image(_filter: object, _config: object, complete: Callable) -> None:
            change_viewport()
            complete(object(), None)

        mac_capture.native.side_effect = capture_image
    else:
        mac_capture.capability.return_value = None
        if backend == 'cli':
            def capture_cli(*_args: object, **_kwargs: object) -> SimpleNamespace:
                change_viewport()
                return SimpleNamespace(returncode=0)

            mac_capture.cli.side_effect = capture_cli
        else:
            mac_capture.cli.return_value = SimpleNamespace(returncode=1)

            def capture_quartz(*_args: object) -> object:
                change_viewport()
                return object()

            mac_capture.quartz.side_effect = capture_quartz

    assert mac_capture.capture.capture(mac_capture.viewport) is None
    assert mac_capture.capture.take_mac_capture_viewport() is None
    assert mac_capture.capture.take_mac_capture_trace() is None
    if backend == 'screen_capture_kit':
        mac_capture.cli.assert_not_called()
    if backend != 'quartz':
        mac_capture.quartz.assert_not_called()


@pytest.mark.parametrize('fault', ['capability', 'bridge', 'callback', 'conversion', 'empty_image'])
def test_capture_falls_back_and_refreshes_failed_screen_capture_kit_filter(
    mac_capture: CaptureHarness, fault: str,
) -> None:
    if fault == 'capability':
        mac_capture.capability.side_effect = TypeError('Capability lookup failed')
    elif fault == 'bridge':
        mac_capture.native.side_effect = TypeError('Native selector rejected the callback')
    elif fault == 'callback':
        mac_capture.native.side_effect = lambda _filter, _config, complete: complete(None, object())
    elif fault == 'conversion':
        mac_capture.convert.side_effect = ValueError('Invalid native image layout')
    else:
        mac_capture.convert.return_value = None

    for _ in range(2):
        frame = mac_capture.capture.capture(mac_capture.viewport)
        assert frame is not None
        assert frame.shape == (180, 200, 3)
        assert frame[0, 0].tolist() == [30, 20, 10]
    assert mac_capture.cli.call_count == 2
    assert mac_capture.capability.call_count == 1
    assert mac_capture.capture._capture_window is None
    assert mac_capture.capture._capture_filter is None
    assert mac_capture.capture._capture_config is None

    mac_capture.clock.return_value = 102.0
    mac_capture.capability.side_effect = None
    mac_capture.native.side_effect = lambda _filter, _config, complete: complete(object(), None)
    mac_capture.convert.side_effect = None
    mac_capture.convert.return_value = np.full((180, 200, 3), 7, dtype=np.uint8)

    frame = mac_capture.capture.capture(mac_capture.viewport)
    assert frame is not None
    assert frame[0, 0].tolist() == [7, 7, 7]
    assert mac_capture.cli.call_count == 2


def test_capture_skips_fallback_when_native_fault_invalidates_window(mac_capture: CaptureHarness) -> None:
    def fail_capture(_filter: object, _config: object, _complete: Callable) -> None:
        mac_capture.window.get_hwnd.return_value = 43
        raise TypeError('Native capture failed after window replacement')

    mac_capture.native.side_effect = fail_capture

    assert mac_capture.capture.capture(mac_capture.viewport) is None
    mac_capture.cli.assert_not_called()
    mac_capture.quartz.assert_not_called()
    assert mac_capture.capture._capture_filter is None
