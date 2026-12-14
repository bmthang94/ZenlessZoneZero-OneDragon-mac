from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from time import perf_counter_ns
from typing import TYPE_CHECKING, TypeVar

import cv2
import numpy as np
from cv2.typing import MatLike
from pyautogui import screenshot as pyautogui_screenshot

from one_dragon.base.controller.pc_screenshot import mac_capture_profile
from one_dragon.base.controller.pc_screenshot.screencapper_base import ScreencapperBase
from one_dragon.base.geometry.rectangle import Rect

if sys.platform == 'darwin':
    import AppKit
    import Quartz

    try:
        import ScreenCaptureKit
    except ImportError:
        ScreenCaptureKit = None

if TYPE_CHECKING:
    from one_dragon.base.controller.pc_game_window import PcGameWindow

CaptureResult = TypeVar('CaptureResult')


class PilScreencapper(ScreencapperBase):
    """使用 PIL (pyautogui) 进行截图的策略"""

    def __init__(self, game_win: PcGameWindow, standard_width: int, standard_height: int) -> None:
        super().__init__(game_win, standard_width, standard_height)
        self._capture_lock: threading.Lock = threading.Lock()
        self._capture_window: tuple[int, Rect] | None = None
        self._capture_filter: ScreenCaptureKit.SCContentFilter | None = None
        self._capture_config: ScreenCaptureKit.SCStreamConfiguration | None = None
        self._capture_retry_after: float = 0
        self._mac_capture_trace: threading.local = threading.local()

    def init(self) -> bool:
        """初始化 PIL 截图方法

        PIL 不需要初始化

        Returns:
            始终返回 True
        """
        return True

    def capture(self, rect: Rect, independent: bool = False) -> MatLike | None:
        """使用 PIL 截图

        Args:
            rect: 截图区域
            independent: 是否独立截图

        Returns:
            截图数组，失败返回 None
        """
        try:
            if sys.platform == 'darwin':
                return self._capture_mac_window(rect)

            img = pyautogui_screenshot(region=(rect.x1, rect.y1, rect.width, rect.height))
            screenshot = np.array(img)
        except Exception:
            return None

        return screenshot

    def _capture_mac_window(self, rect: Rect) -> MatLike | None:
        """Capture the content area, converting screen points to Retina pixels."""
        trace = os.environ.get('OD_PLAYCOVER_TRACE') == '1'
        self._mac_capture_trace.viewport = None
        self._mac_capture_trace.details = None
        window_id = self.game_win.get_hwnd()
        outer = self.game_win.window_rect
        if window_id is None or outer is None or outer.width <= 0 or outer.height <= 0:
            return None
        if self.game_win.win_rect != rect:
            return None
        if not (
            outer.x1 <= rect.x1 < rect.x2 <= outer.x2
            and outer.y1 <= rect.y1 < rect.y2 <= outer.y2
        ):
            return None

        screenshot = None
        if trace:
            mac_capture_profile.before_native()
            waiting_ns = perf_counter_ns()
        with self._capture_lock:
            if trace:
                native_start_ns = perf_counter_ns()
            try:
                image_ref = self._capture_screen_kit(window_id, outer)
                if trace:
                    native_done_ns = perf_counter_ns()
                if image_ref is not None:
                    screenshot = self._mac_image_to_rgb(image_ref, rect, outer)
                    if trace:
                        rgb_done_ns = perf_counter_ns()
                    if screenshot is None:
                        raise RuntimeError('Could not convert the ScreenCaptureKit image')
            except Exception:
                # Native selectors, callbacks, and image conversion can all fail.
                self._clear_screen_kit_filter()
                self._capture_retry_after = time.monotonic() + 1

        if not self._mac_window_matches(window_id, outer, rect):
            return None
        if screenshot is not None:
            self._mac_capture_trace.viewport = (window_id, rect)
            if trace:
                self._record_mac_capture('screen_capture_kit', outer, rect, image_ref=image_ref)
                self._mac_capture_trace.details.update(
                    capture_lock_wait_ms=(native_start_ns - waiting_ns) / 1_000_000,
                    screen_capture_kit_ms=(native_done_ns - native_start_ns) / 1_000_000,
                    rgb_conversion_ms=(rgb_done_ns - native_done_ns) / 1_000_000,
                )
            return screenshot

        # On macOS 14+ / 15+, CGWindowListCreateImage against PlayCover/Metal windows
        # stalls for 30s or returns None. /usr/sbin/screencapture is Apple's native
        # system utility that captures window ID without stall (~0.2s).
        # -o avoids window shadow so cropped geometry matches outer window bounds exactly.
        tmp_capture = Path('/tmp/od_screencap.png')
        cli_size = None
        try:
            res = subprocess.run(
                ['/usr/sbin/screencapture', '-l', str(window_id), '-o', '-x', str(tmp_capture)],
                capture_output=True,
                timeout=2,
            )
            if res.returncode == 0 and tmp_capture.is_file():
                img = cv2.imread(str(tmp_capture))
                if img is not None and img.shape[0] > 0 and img.shape[1] > 0:
                    height, width = img.shape[:2]
                    x1 = round((rect.x1 - outer.x1) * width / outer.width)
                    y1 = round((rect.y1 - outer.y1) * height / outer.height)
                    x2 = round((rect.x2 - outer.x1) * width / outer.width)
                    y2 = round((rect.y2 - outer.y1) * height / outer.height)
                    if x2 > x1 and y2 > y1:
                        cropped = img[y1:y2, x1:x2]
                        screenshot = cv2.cvtColor(cropped, cv2.COLOR_BGR2RGB)
                        cli_size = (width, height)
        except Exception:
            pass

        if not self._mac_window_matches(window_id, outer, rect):
            return None
        if screenshot is not None:
            self._mac_capture_trace.viewport = (window_id, rect)
            if trace:
                self._record_mac_capture('screencapture_png', outer, rect, size=cli_size)
            return screenshot

        image_ref = Quartz.CGWindowListCreateImage(
            Quartz.CGRectNull,
            Quartz.kCGWindowListOptionIncludingWindow,
            window_id,
            Quartz.kCGWindowImageBoundsIgnoreFraming,
        )
        if image_ref is None:
            return None
        screenshot = self._mac_image_to_rgb(image_ref, rect, outer)
        if not self._mac_window_matches(window_id, outer, rect):
            return None
        if screenshot is not None:
            self._mac_capture_trace.viewport = (window_id, rect)
            if trace:
                self._record_mac_capture('quartz', outer, rect, image_ref=image_ref)
        return screenshot

    @mac_capture_profile.measure('metadata')
    def _record_mac_capture(
        self, backend: str, outer: Rect, rect: Rect, *,
        size: tuple[int, int] | None = None, image_ref: Quartz.CGImageRef | None = None,
    ) -> None:
        offset = rect.x1 - outer.x1, rect.y1 - outer.y1, rect.x2 - outer.x1, rect.y2 - outer.y1
        details = {
            'backend': backend,
            'rgb_conversion': 'bgr_to_rgb' if backend == 'screencapture_png' else 'quartz_srgb',
            'outer_size_pt': (outer.width, outer.height),
            'viewport_pt': offset,
        }
        mac_capture_profile.attach(details)
        self._mac_capture_trace.details = details
        # Native metadata is optional even after a successful conversion.
        if image_ref is not None:
            with suppress(Exception):
                size = (int(Quartz.CGImageGetWidth(image_ref)), int(Quartz.CGImageGetHeight(image_ref)))
            with suppress(Exception):
                space = Quartz.CGImageGetColorSpace(image_ref)
                name = Quartz.CGColorSpaceGetName(space) if space is not None else None
                details['source_color_space'] = str(name) if name is not None else None
        if size is not None:
            details.update(
                source_size_px=size,
                viewport_px=(
                    round(offset[0] * size[0] / outer.width), round(offset[1] * size[1] / outer.height),
                    round(offset[2] * size[0] / outer.width), round(offset[3] * size[1] / outer.height),
                ),
            )

    def take_mac_capture_trace(self) -> dict[str, object] | None:
        """Consume capture metadata for the current screenshot thread."""
        details = getattr(self._mac_capture_trace, 'details', None)
        self._mac_capture_trace.details = None
        return details

    def take_mac_capture_viewport(self) -> tuple[int, Rect] | None:
        """Consume the window and viewport validated for this capture."""
        viewport = getattr(self._mac_capture_trace, 'viewport', None)
        self._mac_capture_trace.viewport = None
        return viewport

    @mac_capture_profile.measure('post_validate')
    def _mac_window_matches(self, window_id: int, outer: Rect, viewport: Rect) -> bool:
        # Accessibility can report a new content viewport within unchanged Quartz bounds.
        return (
            self.game_win.get_hwnd() == window_id
            and self.game_win.window_rect == outer
            and self.game_win.win_rect == viewport
        )

    def _capture_screen_kit(self, window_id: int, outer: Rect) -> Quartz.CGImageRef | None:
        """Capture a full window image while the caller holds the capture lock."""
        if time.monotonic() < self._capture_retry_after:
            return None
        if ScreenCaptureKit is None or not hasattr(ScreenCaptureKit, 'SCScreenshotManager') or AppKit.NSApp() is None:
            return None

        window_key = (window_id, outer)
        if self._capture_window != window_key:
            get_content = ScreenCaptureKit.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_
            content = self._wait_for_capture(lambda completion: get_content(True, True, completion))
            window = next(w for w in content.windows() if w.windowID() == window_id)
            capture_filter = ScreenCaptureKit.SCContentFilter.alloc().initWithDesktopIndependentWindow_(window)
            scale = capture_filter.pointPixelScale()
            capture_config = ScreenCaptureKit.SCStreamConfiguration.alloc().init()
            capture_config.setWidth_(round(outer.width * scale))
            capture_config.setHeight_(round(outer.height * scale))
            capture_config.setShowsCursor_(False)
            capture_config.setIgnoreShadowsSingleWindow_(True)
            self._capture_window = window_key
            self._capture_filter = capture_filter
            self._capture_config = capture_config
        capture_image = ScreenCaptureKit.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_
        return self._wait_for_capture(
            lambda completion: capture_image(self._capture_filter, self._capture_config, completion)
        )

    @staticmethod
    def _wait_for_capture(
        start: Callable[[Callable[[CaptureResult | None, object], None]], None],
    ) -> CaptureResult:
        completed = threading.Event()
        result: CaptureResult | None = None

        def receive(value: CaptureResult | None, error: object) -> None:
            nonlocal result
            if error is None:
                result = value
            completed.set()

        start(receive)
        if not completed.wait(timeout=0.5):
            raise TimeoutError('ScreenCaptureKit callback timed out')
        if result is None:
            raise RuntimeError('ScreenCaptureKit returned no result')
        return result

    @staticmethod
    def _mac_image_to_rgb(image_ref: Quartz.CGImageRef, rect: Rect, outer: Rect) -> MatLike | None:
        width = int(Quartz.CGImageGetWidth(image_ref))
        height = int(Quartz.CGImageGetHeight(image_ref))
        if width <= 0 or height <= 0:
            return None

        x1 = round((rect.x1 - outer.x1) * width / outer.width)
        y1 = round((rect.y1 - outer.y1) * height / outer.height)
        x2 = round((rect.x2 - outer.x1) * width / outer.width)
        y2 = round((rect.y2 - outer.y1) * height / outer.height)
        if x2 <= x1 or y2 <= y1:
            return None
        cropped_ref = Quartz.CGImageCreateWithImageInRect(
            image_ref,
            Quartz.CGRectMake(x1, y1, x2 - x1, y2 - y1),
        )
        if cropped_ref is None:
            return None
        image_ref = cropped_ref
        width = int(Quartz.CGImageGetWidth(image_ref))
        height = int(Quartz.CGImageGetHeight(image_ref))

        srgb_space = Quartz.CGColorSpaceCreateWithName(
            Quartz.kCGColorSpaceSRGB
        )
        buffer = bytearray(height * width * 4)
        context = Quartz.CGBitmapContextCreate(
            buffer,
            width,
            height,
            8,
            width * 4,
            srgb_space,
            Quartz.kCGImageAlphaPremultipliedLast
            | Quartz.kCGBitmapByteOrder32Big,
        )
        if context is None:
            return None

        Quartz.CGContextDrawImage(
            context,
            Quartz.CGRectMake(0, 0, width, height),
            image_ref,
        )
        screenshot = np.frombuffer(buffer, dtype=np.uint8).reshape(
            (height, width, 4)
        )[:, :, :3].copy()
        return screenshot

    def _clear_screen_kit_filter(self) -> None:
        self._capture_window = None
        self._capture_filter = None
        self._capture_config = None

    def cleanup(self) -> None:
        with self._capture_lock:
            self._clear_screen_kit_filter()
            self._capture_retry_after = 0
