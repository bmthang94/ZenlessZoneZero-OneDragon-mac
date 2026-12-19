from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING

import pyautogui
from cv2.typing import MatLike
from pynput import keyboard

from one_dragon.base.controller.controller_base import ControllerBase
from one_dragon.base.controller.macos_vhid import (
    HelperStartupUnconfirmed,
    MacVirtualHIDMouse,
    current_mouse_cursor_trace,
    mouse_click_boundary,
    read_mac_cursor_position,
    resolve_macos_hid_key,
)
from one_dragon.base.controller.pc_button import pc_button_utils
from one_dragon.base.controller.pc_button.keyboard_mouse_controller import (
    KeyboardMouseController,
)
from one_dragon.base.controller.pc_button.pc_button_controller import PcButtonController
from one_dragon.base.controller.pc_game_window import PcGameWindow
from one_dragon.base.controller.pc_screenshot import mac_capture_profile
from one_dragon.base.controller.pc_screenshot.pc_screenshot_controller import (
    PcScreenshotController,
)
from one_dragon.base.geometry.point import Point
from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputHold,
    RunInputRejected,
    RunInputRevoked,
    RunInputToken,
    bind_run_hold,
    cleanup_has_no_device,
    guard_bound_native_write,
    in_run_cleanup,
    is_run_cleanup,
    pending_start_resources,
    require_run_input,
    reserve_run_input,
)
from one_dragon.utils.i18_utils import gt
from one_dragon.utils.log_utils import log

if TYPE_CHECKING:
    from one_dragon.base.controller.drag_timing import DragTiming


# A virtual HID move can leave the Quartz position one subpixel step from its target.
_PROMPT_CURSOR_QUANTUM_PT = 1 / 256


def _move_cursor(x: int, y: int) -> None:
    if sys.platform == 'darwin':
        with reserve_run_input():
            guard_bound_native_write()
            pyautogui.moveTo(x, y)
    else:
        pyautogui.moveTo(x, y)


class PcControllerBase(ControllerBase):

    SLEEP_BEFORE_DRAG_END: float = 0.2
    DRAG_MIN_DURATION: float = 0.1
    MAC_MOUSE_MOVE_SETTLE: float = 0.1
    MAC_ACTIVE_SETTLE: float = 0.1
    TOUCH_PRESS_WAIT: float = 0.05

    def __init__(self,
                 screenshot_method: str,
                 standard_width: int = 1920,
                 standard_height: int = 1080,
                 keyboard_mouse_controller: KeyboardMouseController | None = None):
        ControllerBase.__init__(self)
        self.standard_width: int = standard_width
        self.standard_height: int = standard_height
        self.game_win: PcGameWindow = PcGameWindow(standard_width, standard_height)

        self.keyboard_controller: KeyboardMouseController = (
            keyboard_mouse_controller
            if keyboard_mouse_controller is not None
            else KeyboardMouseController()
        )
        self.btn_controller: PcButtonController = self.keyboard_controller
        self.screenshot_controller: PcScreenshotController = PcScreenshotController(self.game_win, standard_width, standard_height)
        self.screenshot_method: str = screenshot_method
        self._mac_virtual_hid_mouse: MacVirtualHIDMouse | None = None
        self._mac_virtual_hid_lock: threading.Lock = threading.Lock()
        self._mac_virtual_hid_closed: bool = False
        self._mac_virtual_hid_pinned: bool = False
        self._managed_run_input: tuple[RunInputAdmission, RunInputToken] | None = None
        self._touch_held: bool = False
        self._run_touch_hold: tuple[MacVirtualHIDMouse, RunInputHold] | None = None
        self._touch_float_pos: tuple[float, float] | None = None  # 触点浮点屏幕坐标(累计,防舍入漂移)
        self._touch_sent_pos: Point | None = None  # 已下发的整数屏幕坐标

    def init_game_win(self) -> bool:
        """
        初始化游戏窗口相关内容
        Returns:
            是否初始化成功
        """
        self.game_win.init_win()
        if self.is_game_window_ready:
            self.screenshot_controller.init_screenshot(self.screenshot_method)
            return True
        else:
            return False

    def init_before_context_run(self) -> bool:
        pyautogui.PAUSE = 0.001  # pyautogui的操作会有延迟, 一些需要低延迟的操作中会取消这个延迟然后恢复延迟, 以免影响其他功能
        pyautogui.FAILSAFE = False  # 禁用 Fail-Safe,防止鼠标接近屏幕的边缘或角落时报错
        if sys.platform == 'darwin':
            try:
                self._get_mac_virtual_hid_mouse()
            except (OSError, RuntimeError, TimeoutError, RunInputRejected):
                log.error('HID startup failed; see classified helper diagnostics')
                return False
        guard_bound_native_write()
        self.init_game_win()
        guard_bound_native_write()
        self.game_win.active()
        guard_bound_native_write()
        return True

    def _settle_startup_helper(self, owner: object, mouse: MacVirtualHIDMouse, admitted: bool) -> None:
        with self._mac_virtual_hid_lock:
            if getattr(self, '_startup_helper', None) != (owner, mouse):
                return
            if admitted and not getattr(self, '_startup_shutdown', False):
                self._startup_helper = None
                return
            # Keep this exact reservation visible throughout external teardown.
            self._startup_closing = True
        failed = False
        if not admitted:
            record = getattr(mouse, '_diagnostic_event', None)
            if record is not None:
                record('admission', 'not_admitted')
        try:
            mouse.close()
        except (OSError, RuntimeError, TimeoutError):
            with self._mac_virtual_hid_lock:
                self._publication_quarantined = True
                failed = True
            log.error('Startup helper teardown is unconfirmed')
        else:
            with self._mac_virtual_hid_lock:
                if self._mac_virtual_hid_mouse is mouse:
                    self._mac_virtual_hid_mouse = None
                self._startup_helper = None
        finally:
            with self._mac_virtual_hid_lock:
                self._startup_closing = False
                resume = (getattr(self, '_deferred_shutdown', False)
                          and getattr(self, '_startup_helper', None) is None)
            if failed:
                self._notify_startup_teardown_failure()
            if resume:
                self.cleanup_after_app_shutdown()

    def _notify_startup_teardown_failure(self) -> None:
        with self._mac_virtual_hid_lock:
            self._shutdown_failed = True
            self._shutdown_in_progress = False
            callbacks = getattr(self, '_shutdown_callbacks', [])
            self._shutdown_callbacks = []
        for callback in callbacks:
            try:
                callback(False)
            except Exception:
                log.error('Startup teardown failure callback failed')

    def startup_lifecycle_lock(self) -> threading.RLock:
        existing = getattr(self, '_startup_lifecycle', None)
        if existing is not None:
            return existing
        with self._mac_virtual_hid_lock:
            if not hasattr(self, '_startup_lifecycle'):
                self._startup_lifecycle = threading.RLock()
            return self._startup_lifecycle

    def terminal_proof_lock(self) -> threading.RLock:
        """Serialize first shutdown intent and the prepared positive rename."""
        return self.__dict__.setdefault('_terminal_proof_lock', threading.RLock())

    def record_shutdown_intent(self) -> None:
        # Do not wait for helper construction or invoke cleanup under this lock.
        with self.terminal_proof_lock():
            self._required_shutdown = True
            if any(getattr(self, name, None) is not None for name in (
                    '_managed_run_input', '_retirement_gate', '_publication_gate', '_finalization_gate')):
                self._deferred_shutdown = True

    def check_startup_controller(self) -> None:
        if (getattr(self, '_startup_shutdown', False)
                or getattr(self, '_mac_virtual_hid_closed', False)
                or getattr(self, '_publication_quarantined', False)):
            raise RunInputRejected('The captured startup controller is retiring')

    def cleanup_after_app_shutdown(self) -> bool:
        """
        清理资源
        """
        with self.startup_lifecycle_lock():
            self._startup_shutdown = True
        with self._mac_virtual_hid_lock:
            if getattr(self, '_startup_helper', None) is not None:
                self._deferred_shutdown = True
                return False
            final_gate = getattr(self, '_finalization_gate', None)
            if getattr(self, '_shutdown_complete', False):
                return True
            if (getattr(self, '_managed_run_input', None) is not None
                    or getattr(self, '_publication_gate', None) is not None
                    or (final_gate is not None and getattr(self, '_finalization_decided', None) is not final_gate)):
                self._deferred_shutdown = True
                return False
            if getattr(self, '_shutdown_in_progress', False):
                return False
            if getattr(self, '_shutdown_complete', False):
                return True
            if getattr(self, '_shutdown_failed', False):
                return False
            self._shutdown_in_progress = True
            self._mac_virtual_hid_closed = True
            mouse = self._mac_virtual_hid_mouse
            self._mac_virtual_hid_mouse = None
        self._finish_app_shutdown(mouse)
        return True

    def _finish_app_shutdown(self, mouse: MacVirtualHIDMouse | None) -> None:
        with self._mac_virtual_hid_lock:
            self._shutdown_helper = mouse
        failed = True
        try:
            try:
                self.btn_controller.reset()
                if sys.platform == 'darwin':
                    # Closing the existing helper covers held inputs; never create
                    # a replacement just to send a release during shutdown.
                    self._touch_held = False
                    self._touch_float_pos = None
                    self._touch_sent_pos = None
                else:
                    self.touch_up()
            finally:
                try:
                    if mouse is not None:
                        mouse.close()
                        log.info('Virtual HID helper CLOSED: peer readiness is false; device neutrality is unverified')
                finally:
                    self.screenshot_controller.cleanup()
            failed = False
        finally:
            with self._mac_virtual_hid_lock:
                self._shutdown_in_progress = False
                self._shutdown_complete = not failed
                self._shutdown_failed = failed
                if not failed:
                    self._shutdown_helper = None
                callbacks = getattr(self, '_shutdown_callbacks', [])
                self._shutdown_callbacks = []
            for callback in callbacks:
                try:
                    callback(not failed)
                except Exception:
                    log.exception('Controller shutdown completion callback failed')

    def on_shutdown_complete(self, callback: Callable[[bool], None]) -> None:
        outcome = None
        with self._mac_virtual_hid_lock:
            if getattr(self, '_shutdown_complete', False):
                outcome = True
            elif getattr(self, '_shutdown_failed', False):
                outcome = False
            else:
                if not hasattr(self, '_shutdown_callbacks'):
                    self._shutdown_callbacks: list[Callable[[bool], None]] = []
                self._shutdown_callbacks.append(callback)
        if outcome is not None:
            callback(outcome)

    def preflight_input(self) -> None:
        """Prepare both macOS HID devices without focusing or sending input."""
        if sys.platform != 'darwin':
            raise RuntimeError('Virtual HID preflight is only available on macOS')
        mouse = self._get_mac_virtual_hid_mouse()
        with self._mac_virtual_hid_lock:
            self._mac_virtual_hid_pinned = True
        mouse.require_input_ready()

    def active_window(self) -> None:
        """
        前置窗口
        """
        self.game_win.init_win()
        self.game_win.active()

    def set_window_title(self, new_title: str) -> None:
        """设置窗口标题。

        Args:
            new_title: 新的窗口标题
        """
        self.game_win.update_win_title(new_title)

    def enable_keyboard(self):
        self.btn_controller = self.keyboard_controller

    def _before_hid_input(self) -> None:
        """Allow a controller to cancel a pending input after device preparation."""

    def _move_cursor_owned(self, x: int, y: int) -> None:
        binding = getattr(self, '_managed_run_input', None)
        if sys.platform == 'darwin' and binding is not None:
            require_run_input(*binding)
        _move_cursor(x, y)

    def _activate_owned(self) -> None:
        binding = getattr(self, '_managed_run_input', None)
        if sys.platform == 'darwin' and binding is not None:
            require_run_input(*binding)
            with reserve_run_input():
                guard_bound_native_write()
                self.game_win.active()
        else:
            self.game_win.active()

    def btn_tap(self, key: str) -> None:
        """点按键盘按键。"""
        if sys.platform == 'darwin' and pc_button_utils.is_mouse_button(key):
            mouse = self._get_mac_virtual_hid_mouse()
            button = pc_button_utils.get_mouse_button(key).name
            self._before_hid_input()
            mouse.click(button=button)
            return
        if sys.platform == 'darwin':
            self._mac_keyboard(key, 'tap', None)
            return
        self.btn_controller.tap(key)

    def btn_press(self, key: str, press_time: float | None = None) -> None:
        """按住键盘按键。"""
        if sys.platform == 'darwin' and pc_button_utils.is_mouse_button(key):
            mouse_button = pc_button_utils.get_mouse_button(key).name
            mouse = self._get_mac_virtual_hid_mouse()
            self._before_hid_input()
            mouse.press(mouse_button)
            if press_time is not None:
                capture_hold = getattr(mouse, 'capture_run_hold', None)
                button_id = {'left': 1, 'right': 2, 'middle': 3}[mouse_button]
                hold = capture_hold(f'mouse:{button_id}') if capture_hold is not None else None
                try:
                    time.sleep(press_time)
                finally:
                    with bind_run_hold(hold) if hold is not None else nullcontext():
                        mouse.release(mouse_button)
            return
        if sys.platform == 'darwin':
            self._mac_keyboard(key, 'press', press_time)
            return
        self.btn_controller.press(key, press_time)

    def btn_release(self, key: str) -> None:
        """释放键。"""
        binding = getattr(self, '_managed_run_input', None)
        if (sys.platform == 'darwin' and binding is not None
                and cleanup_has_no_device(*binding, self)):
            return
        if sys.platform == 'darwin' and pc_button_utils.is_mouse_button(key):
            self._get_release_helper().release(
                pc_button_utils.get_mouse_button(key).name
            )
            return
        if sys.platform == 'darwin':
            self._mac_keyboard(key, 'release', None)
            return
        self.btn_controller.release(key)

    def _mac_keyboard(self, key: str, action: str, press_time: float | None) -> None:
        """用虚拟键盘把按键送进 PlayCover。窗口不在前台时先激活。"""
        binding = getattr(self, '_managed_run_input', None)
        owned_release = action == 'release' and binding is not None and is_run_cleanup(*binding)
        hid = self._get_release_helper() if action == 'release' and (binding is not None or (in_run_cleanup() and getattr(self, '_managed_helper_intent', False))) else None
        if not owned_release and not self.game_win.is_win_active:
            self._activate_owned()
            time.sleep(self.MAC_ACTIVE_SETTLE)
        try:
            kind, code = resolve_macos_hid_key(key)
        except ValueError as error:
            log.error(gt('macOS 键盘输入失败: %(v)s', model='log'), {'v': error})
            raise
        if hid is None:
            hid = self._get_mac_virtual_hid_mouse()
        if action != 'release':
            self._before_hid_input()
        if (getattr(hid, '_run_input_binding', None) is not None
                and action == 'press' and press_time is not None):
            down = hid.modifier_down if kind == 'mod' else hid.key_down
            up = hid.modifier_up if kind == 'mod' else hid.key_up
            resource = f'{kind}:{code}'
            try:
                down(code)
            except Exception as press_error:
                hold = hid.capture_run_hold(resource)
                if hold is not None:
                    try:
                        with bind_run_hold(hold):
                            up(code)
                    except Exception as release_error:
                        raise ExceptionGroup('Timed key press and recovery failed', [press_error, release_error]) from None
                raise
            hold = hid.capture_run_hold(resource)
            if hold is None:
                raise RunInputRevoked('The timed key hold has already ended')
            try:
                time.sleep(press_time)
            finally:
                with bind_run_hold(hold):
                    up(code)
            return
        if kind == 'mod':
            if action == 'release':
                hid.modifier_up(code)
            elif press_time is None and action == 'press':
                hid.modifier_down(code)
            else:
                hid.modifier_tap(code, 0.02 if press_time is None else press_time)
            return
        if action == 'release':
            hid.key_up(code)
        elif press_time is None and action == 'press':
            hid.key_down(code)
        else:
            hid.key_tap(code, 0.02 if press_time is None else press_time)

    def register_run_input(self, owner: RunInputAdmission, token: RunInputToken) -> None:
        if not self._mac_virtual_hid_lock.acquire(blocking=False):
            raise RunInputRejected('The controller is busy')
        try:
            existing = getattr(self, '_managed_run_input', None)
            if (existing is not None or getattr(self, '_startup_helper', None) is not None
                    or getattr(self, '_startup_shutdown', False)
                    or getattr(self, '_required_shutdown', False)
                    or getattr(self, '_retirement_gate', None) is not None
                    or getattr(self, '_publication_gate', None) is not None
                    or getattr(self, '_finalization_gate', None) is not None
                    or getattr(self, '_publication_quarantined', False)
                    or getattr(self, '_mac_virtual_hid_closed', False)):
                raise RunInputRejected('The controller already has an input owner')
            self._managed_helper_intent = True
            mouse = self._mac_virtual_hid_mouse
            if mouse is not None:
                if not mouse.is_running():
                    raise RunInputRejected('The existing helper is unavailable')
                mouse.enroll_run_input(owner, token, blocking=False)
            self._last_publication = None
            self._managed_run_input = (owner, token)
        finally:
            self._mac_virtual_hid_lock.release()

    def detach_run_input(
        self, owner: RunInputAdmission, token: RunInputToken, *, pending: bool, retain_gate: bool = False,
        expected_helper: MacVirtualHIDMouse | None = None,
    ) -> bool:
        with self._mac_virtual_hid_lock:
            if getattr(self, '_managed_run_input', None) != (owner, token):
                return False
            mouse = self._mac_virtual_hid_mouse
            if retain_gate and mouse is not expected_helper:
                return False
            if mouse is not None:
                if pending:
                    mouse.cancel_run_input(owner, token)
                else:
                    if not mouse.is_running() or not owner.can_retire_device(token, mouse):
                        return False
                    mouse.retire_run_input(owner, token)
            elif not pending and not owner.can_retire_registration(token):
                raise RunInputRejected('The input run is not ready for retirement')
            if not retain_gate:
                self._managed_run_input = None
            resume = (not retain_gate and getattr(self, '_deferred_shutdown', False)
                      and getattr(self, '_retirement_gate', None) is None
                      and getattr(self, '_publication_gate', None) is None
                      and getattr(self, '_finalization_gate', None) is None)
        if resume:
            try:
                self.cleanup_after_app_shutdown()
            except Exception:
                # The shutdown owner has already recorded failure and notified observers.
                if sys.platform == 'darwin':
                    log.error('Detached input shutdown could not confirm helper closure')
                else:
                    log.exception('Detached input shutdown could not confirm helper closure')
        return True

    def finish_run_input_retirement(
        self, owner: RunInputAdmission, token: RunInputToken, expected_helper: MacVirtualHIDMouse | None,
    ) -> bool:
        with self._mac_virtual_hid_lock:
            if getattr(self, '_managed_run_input', None) != (owner, token):
                return False
            mouse = self._mac_virtual_hid_mouse
            if mouse is not expected_helper:
                return False
            if mouse is not None and getattr(mouse, '_run_input_binding', None) is not None:
                return False
            self._managed_run_input = None
            self._retirement_gate = (owner, token)
            return True

    def release_run_input_retirement(self, owner: RunInputAdmission, token: RunInputToken) -> bool:
        with self._mac_virtual_hid_lock:
            if getattr(self, '_retirement_gate', None) != (owner, token):
                return False
            self._retirement_gate = None
            return True

    def prepare_run_input_publication(self, owner: RunInputAdmission, token: RunInputToken) -> object | None:
        with self._mac_virtual_hid_lock:
            if (getattr(self, '_retirement_gate', None) != (owner, token)
                    or getattr(self, '_publication_gate', None) is not None
                    or getattr(self, '_mac_virtual_hid_closed', False)):
                return None
            capability = object()
            self._publication_gate = capability
            return capability

    def end_run_input_publication(self, capability: object) -> str:
        return self._settle_run_input_publication(capability)

    def begin_run_input_finalization(self, capability: object) -> None:
        with self._mac_virtual_hid_lock:
            if getattr(self, '_publication_gate', None) is not capability:
                raise RunInputRejected('Finalization does not own controller publication')
            self._finalization_gate: object | None = capability
            self._finalization_decided: object | None = None

    def publish_run_input_finalization(self, capability: object, publish: Callable[[], None]) -> None:
        """Arbitrate requested teardown at the atomic seal, after all file syncing."""
        while True:
            with self.terminal_proof_lock(), self._mac_virtual_hid_lock:
                if (getattr(self, '_finalization_gate', None) is not capability
                        or getattr(self, '_shutdown_failed', False)
                        or getattr(self, '_stop_publication_failed', False)
                        or getattr(self, '_shutdown_in_progress', False)):
                    raise RunInputRejected('Controller teardown is incomplete or failed')
                if getattr(self, '_shutdown_complete', False):
                    self._deferred_shutdown = False
                elif getattr(self, '_required_shutdown', False):
                    self._deferred_shutdown = True
                if not getattr(self, '_deferred_shutdown', False):
                    # Only the already-prepared atomic rename runs under this lock.
                    publish()
                    self._finalization_decided = capability
                    return
                self._deferred_shutdown = False
                self._shutdown_in_progress = True
                self._mac_virtual_hid_closed = True
                mouse = self._mac_virtual_hid_mouse
                self._mac_virtual_hid_mouse = None
            self._finish_app_shutdown(mouse)

    def end_run_input_finalization(self, capability: object) -> None:
        with self._mac_virtual_hid_lock:
            if getattr(self, '_finalization_gate', None) is not capability:
                raise RunInputRejected('Controller finalization ownership changed')
            self._finalization_gate = None

    def _settle_run_input_publication(self, capability: object) -> str:
        mouse = None
        shutdown = False
        with self._mac_virtual_hid_lock:
            if getattr(self, '_publication_gate', None) is not capability:
                return 'stale'
            self._publication_gate = None
            self._last_publication = capability
            if getattr(self, '_deferred_shutdown', False):
                self._deferred_shutdown = False
                self._shutdown_in_progress = True
                self._mac_virtual_hid_closed = True
                mouse = self._mac_virtual_hid_mouse
                self._mac_virtual_hid_mouse = None
                shutdown = True
        if shutdown:
            self._finish_app_shutdown(mouse)
        return 'shutdown' if shutdown else 'released'

    def quarantine_run_input_publication(self, capability: object) -> None:
        with self._mac_virtual_hid_lock:
            if (getattr(self, '_publication_gate', None) is capability
                    or getattr(self, '_last_publication', None) is capability):
                self._publication_quarantined = True

    def run_input_publication_valid(self, capability: object, expected_helper: MacVirtualHIDMouse | None) -> bool:
        with self._mac_virtual_hid_lock:
            return (getattr(self, '_publication_gate', None) is capability
                    and getattr(self, '_retirement_gate', None) is None
                    and getattr(self, '_managed_run_input', None) is None
                    and not getattr(self, '_mac_virtual_hid_closed', False)
                    and self._mac_virtual_hid_mouse is expected_helper
                    and (expected_helper is None or expected_helper.is_running()))

    def managed_run_helper(self, owner: RunInputAdmission, token: RunInputToken) -> MacVirtualHIDMouse | None:
        with self._mac_virtual_hid_lock:
            if getattr(self, '_managed_run_input', None) != (owner, token):
                raise RunInputRejected('The controller belongs to a different input run')
            return self._mac_virtual_hid_mouse

    def _get_release_helper(self) -> MacVirtualHIDMouse:
        binding = getattr(self, '_managed_run_input', None)
        if binding is None and not getattr(self, '_managed_helper_intent', False):
            return self._get_mac_virtual_hid_mouse()
        if not in_run_cleanup():
            return self._get_mac_virtual_hid_mouse()
        if binding is None or not is_run_cleanup(*binding):
            raise RunInputRejected('Cleanup has no exact controller enrollment')
        with self._mac_virtual_hid_lock:
            mouse = self._mac_virtual_hid_mouse
            if (getattr(self, '_managed_run_input', None) != binding
                    or mouse is None or getattr(self, '_mac_virtual_hid_closed', False)
                    or getattr(mouse, '_run_input_binding', None) != binding):
                raise RunInputRejected('The exact cleanup helper is detached or retiring')
            return mouse

    def _get_mac_virtual_hid_mouse(self) -> MacVirtualHIDMouse:
        try:
            return self._lookup_mac_virtual_hid_mouse()
        except HelperStartupUnconfirmed:
            self._notify_startup_teardown_failure()
            raise

    def _lookup_mac_virtual_hid_mouse(self) -> MacVirtualHIDMouse:
        with self._mac_virtual_hid_lock:
            startup = getattr(self, '_startup_helper', None)
            resources = pending_start_resources()
            if startup is not None and (startup[0] is not resources or getattr(self, '_startup_closing', False)):
                raise RunInputRejected('Startup helper is reserved or its teardown is unconfirmed')
            if (getattr(self, '_retirement_gate', None) is not None
                    or getattr(self, '_publication_gate', None) is not None
                    or getattr(self, '_finalization_gate', None) is not None
                    or getattr(self, '_publication_quarantined', False)):
                raise RunInputRejected('The previous input run is still retiring')
            if getattr(self, '_mac_virtual_hid_closed', False):
                raise RuntimeError('Virtual HID controller is shutting down')
            self.check_startup_controller()
            if getattr(self, '_mac_virtual_hid_pinned', False) and (
                self._mac_virtual_hid_mouse is None or not self._mac_virtual_hid_mouse.is_running()
            ):
                raise RuntimeError('The preflighted virtual HID helper is unavailable')
            if self._mac_virtual_hid_mouse is not None and not self._mac_virtual_hid_mouse.is_running():
                if getattr(self, '_managed_run_input', None) is not None:
                    raise RunInputRejected('The managed helper is unavailable')
                self._mac_virtual_hid_mouse.close()
                self._mac_virtual_hid_mouse = None
            if self._mac_virtual_hid_mouse is None:
                binding = getattr(self, '_managed_run_input', None)
                if binding is not None:
                    require_run_input(*binding)
                    if not binding[0].is_open(binding[1]):
                        raise RunInputRevoked('The input run is no longer open')
                try:
                    self._mac_virtual_hid_mouse = MacVirtualHIDMouse()
                    if resources is not None:
                        mouse = self._mac_virtual_hid_mouse
                        self._startup_helper = (resources, mouse)
                        resources.callbacks.append(lambda admitted: self._settle_startup_helper(resources, mouse, admitted))
                except HelperStartupUnconfirmed as e:
                    self._mac_virtual_hid_mouse = e.helper
                    self._startup_helper = (object(), e.helper)
                    self._publication_quarantined = True
                    raise
                except (OSError, RuntimeError, TimeoutError) as e:
                    raise RuntimeError(gt('macOS 虚拟 HID 初始化失败，请检查 Karabiner 虚拟 HID 服务：{error}', model='log').format(error=e)) from e
                if binding is not None:
                    try:
                        self._mac_virtual_hid_mouse.enroll_run_input(*binding)
                    except BaseException:
                        self._managed_enrollment_failed = True
                        raise
            if getattr(self, '_managed_enrollment_failed', False):
                raise RunInputRejected('The managed helper enrollment failed')
            binding = getattr(self, '_managed_run_input', None)
            if binding is not None and getattr(self._mac_virtual_hid_mouse, '_run_input_binding', None) != binding:
                raise RunInputRejected('The managed helper was replaced')
            return self._mac_virtual_hid_mouse

    @property
    def is_game_window_ready(self) -> bool:
        """游戏窗口是否已经准备好了。"""
        return self.game_win.is_win_valid

    @property
    def background_mode(self) -> bool:
        """后台模式开关。macOS 当前仅支持前台模式。"""
        return False

    def close_game(self) -> None:
        if sys.platform == 'darwin' and not self.game_win.is_win_valid:
            return
        win = self.game_win.get_win()
        if win is None:
            return
        try:
            win.close()
            log.info(gt('关闭游戏成功', model='log'))
        except Exception:
            log.error(gt('关闭游戏失败', model='log'), exc_info=True)

    @mac_capture_profile.frame()
    def get_screenshot(self, independent: bool = False) -> MatLike | None:
        if sys.platform == 'darwin':
            # Readiness may fail before reaching the capture backend.
            self.screenshot_controller.take_mac_capture_trace()
        if self.is_game_window_ready:
            # 确保截图器已初始化
            if not independent and self.screenshot_controller.active_strategy_name is None:
                self.screenshot_controller.init_screenshot(self.screenshot_method)
            return self.screenshot_controller.get_screenshot(independent)
        else:
            raise RuntimeError('游戏窗口未就绪')

    def enable_foreground_mode(self) -> None:
        """启用前台键鼠模式。"""
        self.enable_keyboard()
        log.info(gt('已启用前台键鼠模式', model='log'))

    def click(self, pos: Point = None, press_time: float = 0.1, pc_alt: bool = False,
              *, raise_on_input_error: bool = False) -> bool:
        """点击位置。

        Args:
            pos: 游戏中的位置 (x,y)
            press_time: 大于0时长按若干秒
            pc_alt: 只在PC端有用 使用ALT键进行点击
        Returns:
            不在窗口区域时不点击 返回False
        """
        return self._foreground_click(pos, press_time, pc_alt, raise_on_input_error=raise_on_input_error)

    @staticmethod
    def _read_prompt_cursor() -> tuple[float, float] | None:
        try:
            return read_mac_cursor_position()
        except (ImportError, OSError, RuntimeError, AttributeError, TypeError, ValueError):
            return None

    def _foreground_click(self, pos: Point | None, press_time: float = 0.1, pc_alt: bool = False,
                          *, raise_on_input_error: bool = False, verify_cursor: bool = False) -> bool:
        """前台点击，可选按住 ALT 解锁光标。

        Args:
            pos: 游戏中的位置 (x,y)，None 时使用当前鼠标位置
            press_time: 大于0时长按
            pc_alt: 是否先按住 ALT 再点击

        Returns:
            是否成功
        """
        cursor_trace = current_mouse_cursor_trace() if verify_cursor else None
        if cursor_trace is not None:
            cursor_trace.mark('map_destination')
        click_pos: Point
        if pos is not None:
            click_pos: Point = self.game_win.game2win_pos(pos)
            if click_pos is None:
                if cursor_trace is not None:
                    cursor_trace.reason = 'destination_unavailable'
                log.error(gt('点击非游戏窗口区域 (%(v)s)', model='log'), {'v': pos})
                return False
        else:
            click_pos = get_current_mouse_pos()

        if cursor_trace is not None:
            cursor_trace.expected = click_pos.tuple()
        alt_pressed = False
        mac_alt_bit: int | None = None
        try:
            if sys.platform == 'darwin':
                mouse = self._get_mac_virtual_hid_mouse()
                # 先激活游戏窗口再按 Alt：切换焦点会让 WindowServer 重置修饰键状态
                if cursor_trace is not None:
                    cursor_trace.mark('initial_focus')
                if not self.game_win.is_win_active:
                    if verify_cursor:
                        if cursor_trace is not None:
                            cursor_trace.reason = 'window_not_active'
                        return False
                    self._activate_owned()
                    time.sleep(self.MAC_ACTIVE_SETTLE)
                if pc_alt:
                    # PlayCover 的 GCKeyboard 收不到 pynput 合成按键，Alt 必须走虚拟 HID
                    _, mac_alt_bit = resolve_macos_hid_key('alt')
                    mouse.modifier_down(mac_alt_bit)
                    alt_pressed = True
                    time.sleep(0.15)
                if cursor_trace is not None:
                    cursor_trace.mark('move_requested')
                self._move_cursor_owned(click_pos.x, click_pos.y)
                if cursor_trace is not None:
                    cursor_trace.record_position('after_move', self._read_prompt_cursor())
                mouse.nudge_cursor()
                if cursor_trace is not None:
                    cursor_trace.record_position('after_nudge', self._read_prompt_cursor())

                def cursor_at_destination() -> None:
                    observed = self._read_prompt_cursor()
                    if cursor_trace is not None:
                        cursor_trace.record_position('cursor_guard', observed)
                    if observed is None:
                        if cursor_trace is not None:
                            cursor_trace.reason = 'cursor_unreadable'
                        raise RuntimeError('Cannot read the prepared click destination')
                    if not (
                        abs(observed[0] - click_pos.x) <= _PROMPT_CURSOR_QUANTUM_PT
                        and abs(observed[1] - click_pos.y) <= _PROMPT_CURSOR_QUANTUM_PT
                    ):
                        if cursor_trace is not None:
                            cursor_trace.reason = 'cursor_mismatch'
                        raise RuntimeError('Mouse moved away from the prepared click destination')

                if not verify_cursor:
                    actual_pos = pyautogui.position()
                    log.info(
                        gt('macOS 鼠标定位: 游戏坐标=%(v)s, 目标桌面坐标=(%(v_2)s, %(v_3)s), 实际桌面坐标=(%(v_4)s, %(v_5)s)', model='log'),
                        {'v': pos, 'v_2': click_pos.x, 'v_3': click_pos.y, 'v_4': actual_pos.x, 'v_5': actual_pos.y},
                    )
                    time.sleep(self.MAC_MOUSE_MOVE_SETTLE)
                self._before_hid_input()
                # Timed prompts verify the cursor after the native queue wait.
                with mouse_click_boundary(cursor_at_destination if verify_cursor else None):
                    mouse.click(press_time=press_time)
                if pc_alt:
                    # Alt 多保持一小段，等游戏处理完 click 事件再松开
                    time.sleep(0.05)
            else:
                if pc_alt:
                    self.keyboard_controller.keyboard.press(keyboard.Key.alt)
                    alt_pressed = True
                    time.sleep(0.2)
                win_click(click_pos, press_time=press_time)
        except (OSError, RuntimeError, TimeoutError) as e:
            if sys.platform == 'darwin':
                log.error('Mouse click failed; see classified helper diagnostics')
            else:
                log.error(gt('鼠标点击失败: %(v)s', model='log'), {'v': e})
            if raise_on_input_error:
                raise
            return False
        finally:
            if alt_pressed:
                if sys.platform == 'darwin' and mac_alt_bit is not None:
                    try:
                        self._get_mac_virtual_hid_mouse().modifier_up(mac_alt_bit)
                    except (OSError, RuntimeError, TimeoutError):
                        log.warning('HID release failed: outcome=alt_release_unconfirmed')
                else:
                    self.keyboard_controller.keyboard.release(keyboard.Key.alt)
        return True

    def drag_to(
        self, end: Point, start: Point | None = None, duration: float = 0.5,
        *, timing: DragTiming | None = None,
    ) -> None:
        """按住拖拽。

        Args:
            end: 拖拽目的点。
            start: 拖拽开始点。
            duration: 未指定 timing 时的原有时长预算。
            timing: 显式指定三段时序；提供时忽略 duration，None 保留原行为。
        """
        if start is None:
            start = get_current_mouse_pos()

        return self._foreground_drag(start, end, duration, timing=timing)

    def _foreground_drag(
        self, start: Point, end: Point, duration: float = 0.5,
        *, timing: DragTiming | None = None,
    ) -> None:
        """前台拖拽：通过 pyautogui 按住拖动。

        Args:
            start: 拖拽起点（游戏坐标）
            end: 拖拽终点（游戏坐标）
            duration: 未指定 timing 时的原有时长预算。
            timing: 显式三段时序，None 保留原行为。
        """
        from_pos = self.game_win.game2win_pos(start)
        if from_pos is None:
            log.error(gt('拖拽起点不在游戏窗口区域 (%(v)s)', model='log'), {'v': start})
            return

        to_pos = self.game_win.game2win_pos(end)
        if to_pos is None:
            log.error(gt('拖拽终点不在游戏窗口区域 (%(v)s)', model='log'), {'v': end})
            return
        if sys.platform == 'darwin':
            binding = getattr(self, '_managed_run_input', None)
            if binding is not None:
                require_run_input(*binding)
            if not self.game_win.is_win_active:
                self._activate_owned()
                time.sleep(self.MAC_ACTIVE_SETTLE)
            mouse = self._get_mac_virtual_hid_mouse()
            drag_mouse(
                from_pos,
                to_pos,
                duration=duration,
                timing=timing,
                button_down=lambda: (mouse.nudge_cursor(), mouse.press('left')),
                button_up=lambda: mouse.release('left'),
                move_step=lambda dx, dy: mouse.move_relative(dx, dy),
            )
        else:
            drag_mouse(from_pos, to_pos, duration=duration, timing=timing)

    def touch_down(self, game_pos: Point) -> bool:
        """在指定游戏坐标按下触点并保持(触屏拖拽的按下阶段)。

        macOS 上走虚拟 HID 鼠标按下,PlayCover 触屏模式将其解释为触摸按下;
        其他平台用 pyautogui.mouseDown。成功后记录按住状态,
        需配合 touch_move_relative / touch_up 使用。

        Args:
            game_pos: 游戏内坐标(1920×1080 空间)

        Returns:
            是否成功按下
        """
        win_pos = self.game_win.game2win_pos(game_pos)
        if win_pos is None:
            log.error(gt('触点不在游戏窗口区域 (%(v)s)', model='log'), {'v': game_pos})
            return False
        try:
            if sys.platform == 'darwin':
                if not self.game_win.is_win_active:
                    self._activate_owned()
                    time.sleep(self.MAC_ACTIVE_SETTLE)
                mouse = self._get_mac_virtual_hid_mouse()
                self._move_cursor_owned(win_pos.x, win_pos.y)
                mouse.nudge_cursor()
                time.sleep(self.MAC_MOUSE_MOVE_SETTLE)
                self._before_hid_input()
                mouse.press('left')
                capture_hold = getattr(mouse, 'capture_run_hold', None)
                hold = capture_hold('mouse:1') if capture_hold is not None else None
                self._run_touch_hold = (mouse, hold) if hold is not None else None
            else:
                pyautogui.moveTo(win_pos.x, win_pos.y)
                pyautogui.mouseDown()
        except (OSError, RuntimeError, TimeoutError) as e:
            log.error(gt('触点按下失败: %(v)s', model='log'), {'v': e})
            return False
        self._touch_held = True
        self._touch_float_pos = (float(win_pos.x), float(win_pos.y))
        self._touch_sent_pos = Point(win_pos.x, win_pos.y)
        # 按下后短暂停顿再移动,确保 PlayCover 把后续位移识别为拖拽而非点击
        time.sleep(self.TOUCH_PRESS_WAIT)
        return True

    def touch_move_relative(self, dx: float, dy: float) -> None:
        """触点保持按下时的相对移动(拖拽路径),参数为屏幕像素。

        未处于按住状态时忽略。与 drag_mouse 成功路径一致:先用
        pyautogui.moveTo 同步真实光标位置(走 WindowServer 事件流),
        再发虚拟 HID 相对位移,PlayCover 才能把两者识别为同一触点的拖拽。
        位移按浮点累计、整数下发,避免逐步取整产生累计漂移。
        """
        if not self._touch_held or self._touch_float_pos is None or self._touch_sent_pos is None:
            return
        fx = self._touch_float_pos[0] + dx
        fy = self._touch_float_pos[1] + dy
        self._touch_float_pos = (fx, fy)
        tx, ty = int(round(fx)), int(round(fy))
        ddx, ddy = tx - self._touch_sent_pos.x, ty - self._touch_sent_pos.y
        if ddx == 0 and ddy == 0:
            return
        self._move_cursor_owned(tx, ty)
        if sys.platform == 'darwin':
            self._get_mac_virtual_hid_mouse().move_relative(ddx, ddy)
        self._touch_sent_pos = Point(tx, ty)

    def touch_up(self) -> None:
        """抬起触点;未按住时为空操作,重复调用安全。"""
        if not self._touch_held:
            return
        self._touch_held = False
        self._touch_float_pos = None
        self._touch_sent_pos = None
        managed_hold = getattr(self, '_run_touch_hold', None)
        self._run_touch_hold = None
        try:
            if sys.platform == 'darwin':
                if managed_hold is None:
                    self._get_release_helper().release('left')
                else:
                    mouse, hold = managed_hold
                    with bind_run_hold(hold):
                        mouse.release('left')
            else:
                pyautogui.mouseUp()
        except (OSError, RuntimeError, TimeoutError) as e:
            log.warning(gt('触点抬起失败: %(v)s', model='log'), {'v': e})
            self._on_touch_release_error(e)

    def _on_touch_release_error(self, error: Exception) -> None:
        """Allow input owners to fail their operation when release is unconfirmed."""

    def touch_drag_hold(
        self, start: Point, end: Point,
        move_time: float = 0.2, hold_time: float = 0.5,
    ) -> bool:
        """按下→沿直线拖到 end→在 end 保持 hold_time→抬起。

        用于摇杆偏转、镜头滑动等需要「按住-拖动-保持」的触屏操作。
        坐标均为 1920×1080 游戏空间。

        Args:
            start: 触点起点(游戏坐标)
            end: 触点终点(游戏坐标)
            move_time: 从 start 拖到 end 的时长(秒)
            hold_time: 到达 end 后保持按住的时长(秒)

        Returns:
            是否成功完成整段拖拽
        """
        from_pos = self.game_win.game2win_pos(start)
        if from_pos is None:
            log.error(gt('触点起点不在游戏窗口区域 (%(v)s)', model='log'), {'v': start})
            return False
        to_pos = self.game_win.game2win_pos(end)
        if to_pos is None:
            log.error(gt('触点终点不在游戏窗口区域 (%(v)s)', model='log'), {'v': end})
            return False
        if not self.touch_down(start):
            return False
        try:
            steps = max(int(move_time / 0.02), 1)
            prev_x, prev_y = from_pos.x, from_pos.y
            for i in range(1, steps + 1):
                t = i / steps
                cx = int(from_pos.x + (to_pos.x - from_pos.x) * t)
                cy = int(from_pos.y + (to_pos.y - from_pos.y) * t)
                if sys.platform == 'darwin':
                    self._move_cursor_owned(cx, cy)
                self.touch_move_relative(cx - prev_x, cy - prev_y)
                prev_x, prev_y = cx, cy
                time.sleep(move_time / steps)
            if hold_time > 0:
                time.sleep(hold_time)
        finally:
            self.touch_up()
        return True

    def scroll(self, down: int, pos: Point | None = None) -> None:
        """向下滚动。

        Args:
            down: 负数时为向上滚动
            pos: 滚动位置 默认分辨率下的游戏窗口里的坐标
        """
        if pos is None:
            pos = get_current_mouse_pos()
        win_pos = self.game_win.game2win_pos(pos)
        if win_pos is None:
            log.error(gt('滚动位置不在游戏窗口区域 (%(v)s)', model='log'), {'v': pos})
            return
        if sys.platform == 'darwin':
            if not self.game_win.is_win_active:
                self._activate_owned()
                time.sleep(self.MAC_ACTIVE_SETTLE)
            mouse = self._get_mac_virtual_hid_mouse()
            self._move_cursor_owned(win_pos.x, win_pos.y)
            mouse.nudge_cursor()
            time.sleep(self.MAC_MOUSE_MOVE_SETTLE)
            mouse.scroll(-down * 5)
            return
        win_scroll(down, win_pos)

    def input_str(self, to_input: str, interval: float = 0.1) -> None:
        """输入文本 需要自己先选择好输入框。

        Args:
            to_input: 文本
        """
        if sys.platform == 'darwin' and getattr(self, '_managed_run_input', None) is not None:
            raise RunInputRejected('Text input is not managed by the battle input owner')
        self.keyboard_controller.keyboard.type(to_input)

    def mouse_move(self, game_pos: Point) -> None:
        """
        鼠标移动到指定的位置
        """
        win_pos = self.game_win.game2win_pos(game_pos)
        if win_pos is not None:
            self._move_cursor_owned(win_pos.x, win_pos.y)
            if sys.platform == 'darwin' and self._mac_virtual_hid_mouse is not None:
                self._mac_virtual_hid_mouse.nudge_cursor()
            time.sleep(0.1)  # 原本 pyautogui 的操作会有0.1s延迟, 现在去掉了, 故在这里加上延迟

    @property
    def center_point(self) -> Point:
        return Point(self.standard_width // 2, self.standard_height // 2)


def win_click(pos: Point = None, press_time: float = 0.1, primary: bool = True):
    """点击鼠标。

    Args:
        pos: 屏幕坐标
        press_time: 按住时间
        primary: 是否点击鼠标主要按键（通常是左键）
    """
    btn = pyautogui.PRIMARY if primary else pyautogui.SECONDARY
    if pos is None:
        pos = get_current_mouse_pos()

    pyautogui.moveTo(pos.x, pos.y)
    pyautogui.mouseDown(button=btn)
    time.sleep(max(0.001, press_time))
    pyautogui.mouseUp(button=btn)


def win_scroll(clicks: int, pos: Point | None = None) -> None:
    """向下滚动。

    Args:
        clicks: 负数时为向上滚动
        pos: 滚动位置 不传入时为鼠标当前位置
    """
    if pos is None:
        pos = get_current_mouse_pos()
    pyautogui.moveTo(pos.x, pos.y)
    pyautogui.scroll(-120 * clicks, pos.x, pos.y)


def drag_mouse(
    start: Point, end: Point, duration: float = 0.5,
    *, timing: DragTiming | None = None,
    button_down: Callable[[], None] | None = None,
    button_up: Callable[[], None] | None = None,
    move_step: Callable[[int, int], None] | None = None,
) -> None:
    """按住鼠标左键进行画面拖动 (消除拖动后的惯性)。

    Args:
        start: 原位置
        end: 拖动位置
        duration: 未指定 timing 时的原有时长预算。
        timing: 显式三段时序，None 保留原行为。
    """

    # 移动到起点并按下
    _move_cursor(start.x, start.y)
    (button_down or pyautogui.mouseDown)()
    try:
        if timing is not None and timing.press_wait > 0:
            time.sleep(timing.press_wait)

        # 默认前台不增加按下等待，保留原有计算方式。
        release_wait = PcControllerBase.SLEEP_BEFORE_DRAG_END if timing is None else timing.release_wait
        move_duration = duration - release_wait if timing is None else timing.move_duration
        duration_drag = max(move_duration, PcControllerBase.DRAG_MIN_DURATION)
        # 分步移动到终点
        steps = max(int(duration_drag / 0.02), 5)
        prev_x = int(start.x)
        prev_y = int(start.y)
        for i in range(1, steps + 1):
            t = i / steps
            cx = int(start.x + (end.x - start.x) * t)
            cy = int(start.y + (end.y - start.y) * t)
            _move_cursor(cx, cy)
            if move_step is not None:
                move_step(cx - prev_x, cy - prev_y)
            prev_x = cx
            prev_y = cy
            time.sleep(duration_drag / steps)
        # 松开之前先定住鼠标以消除滑动惯性
        time.sleep(release_wait)
    finally:
        (button_up or pyautogui.mouseUp)()


def get_current_mouse_pos() -> Point:
    """获取鼠标当前坐标。"""
    pos = pyautogui.position()
    return Point(pos.x, pos.y)
