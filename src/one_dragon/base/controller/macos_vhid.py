from __future__ import annotations

import os
import selectors
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Literal, TextIO

from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputHold,
    RunInputNativeRejected,
    RunInputPrewriteRejected,
    RunInputRejected,
    RunInputRevoked,
    RunInputToken,
    acknowledge_managed_release,
    guard_bound_native_write,
    mark_bound_device_uncertain,
    pending_start_resources,
    reject_unmanaged_run_release,
    require_run_input,
    reserve_managed_release,
    reserve_run_input,
)
from one_dragon.utils.log_utils import log


@dataclass
class MouseCursorTrace:
    """Collect timed prompt observations for logging after the HID lock is released."""

    started_at: float = field(default_factory=lambda: time.time())
    started: float = field(default_factory=lambda: monotonic())
    stage: str | None = None
    elapsed_ms: dict[str, float] = field(default_factory=dict)
    positions: dict[str, tuple[float, float] | None] = field(default_factory=dict)
    expected: tuple[int, int] | None = None
    reason: str | None = None

    def mark(self, stage: str) -> None:
        self.stage = stage
        self.elapsed_ms[stage] = round((monotonic() - self.started) * 1000, 3)

    def record_position(self, stage: str, point: tuple[float, float] | None) -> None:
        self.mark(stage)
        self.positions[stage] = point

    def fields(self) -> dict[str, object]:
        return {
            'started_at': self.started_at, 'stage': self.stage,
            'elapsed_ms': self.elapsed_ms, 'units': 'desktop_points',
            'expected': self.expected, 'observed': self.positions, 'reason': self.reason,
        }


@dataclass
class MouseClickTrace:
    """Record the click command itself, independently of pointer movement."""

    outcome: str = 'prewrite_rejected'
    write_attempted_at: float | None = None
    written_at: float | None = None
    reply_at: float | None = None


@dataclass
class MouseSubmission:
    """One synchronous input, scoped to the caller even when the device is shared."""

    check: Callable[[], object]
    submitted_at: float | None = None
    prepare: Callable[[], None] | None = None
    unconfirmed_press_mouse: MacVirtualHIDMouse | None = None
    cursor_trace: MouseCursorTrace | None = None
    click_trace: MouseClickTrace | None = None


_submission: ContextVar[MouseSubmission | None] = ContextVar('mouse_submission', default=None)


@contextmanager
def observe_mouse_input(
    check: Callable[[], object], *, prepare: Callable[[], None] | None = None,
    cursor_trace: MouseCursorTrace | None = None,
    click_trace: MouseClickTrace | None = None,
) -> Iterator[MouseSubmission]:
    submission = MouseSubmission(check, prepare=prepare, cursor_trace=cursor_trace, click_trace=click_trace)
    token = _submission.set(submission)
    try:
        yield submission
    finally:
        _submission.reset(token)


def current_mouse_cursor_trace() -> MouseCursorTrace | None:
    submission = _submission.get()
    return submission.cursor_trace if submission is not None else None


def read_mac_cursor_position() -> tuple[float, float] | None:
    """Read raw desktop points in the same Quartz space as the absolute move."""
    import Quartz

    event = Quartz.CGEventCreate(None)
    if event is None:
        return None
    location = Quartz.CGEventGetLocation(event)
    return float(location.x), float(location.y)


@contextmanager
def mouse_click_boundary(verify_destination: Callable[[], None] | None = None) -> Iterator[None]:
    """Use the call time only if a successful backend has no separate write queue."""
    submission = _submission.get()
    if submission is None:
        if verify_destination is not None:
            verify_destination()
        yield
        return
    submission.submitted_at = None
    started = time.time()
    original_check = submission.check
    if verify_destination is not None:
        def check() -> None:
            verify_destination()
            original_check()

        submission.check = check
    try:
        yield
    finally:
        submission.check = original_check
    if submission.submitted_at is None:
        submission.submitted_at = started


# 修饰键走 HID 报告里的 modifier 位，不能当成普通按键 usage。
_MODIFIER_BITS: dict[str, int] = {
    'ctrl': 0x01,
    'ctrl_l': 0x01,
    'ctrl_r': 0x10,
    'shift': 0x02,
    'shift_l': 0x02,
    'shift_r': 0x20,
    'alt': 0x04,
    'alt_l': 0x04,
    'alt_r': 0x40,
    'alt_gr': 0x40,
    'option': 0x04,
    'cmd': 0x08,
    'cmd_l': 0x08,
    'cmd_r': 0x80,
    'win': 0x08,
    'command': 0x08,
}

_NAMED_KEY_USAGES: dict[str, int] = {
    'enter': 0x28,
    'return': 0x28,
    'esc': 0x29,
    'escape': 0x29,
    'backspace': 0x2A,
    'tab': 0x2B,
    'space': 0x2C,
    'spacebar': 0x2C,
    'caps_lock': 0x39,
    'print_screen': 0x46,
    'scroll_lock': 0x47,
    'pause': 0x48,
    'insert': 0x49,
    'home': 0x4A,
    'page_up': 0x4B,
    'delete': 0x4C,
    'end': 0x4D,
    'page_down': 0x4E,
    'right': 0x4F,
    'left': 0x50,
    'down': 0x51,
    'up': 0x52,
    '-': 0x2D,
    '=': 0x2E,
    '[': 0x2F,
    ']': 0x30,
    '\\': 0x31,
    ';': 0x33,
    "'": 0x34,
    '`': 0x35,
    ',': 0x36,
    '.': 0x37,
    '/': 0x38,
}


def resolve_macos_hid_key(key: str) -> tuple[Literal['key', 'mod'], int]:
    """把一条龙的按键名转成虚拟键盘的 usage 或修饰键位。

    不认识的按键直接报错。不能退回 pynput：PlayCover 的 GCKeyboard 收不到那种合成按键。
    """
    normalized = key.strip().lower()
    modifier_bit = _MODIFIER_BITS.get(normalized)
    if modifier_bit is not None:
        return 'mod', modifier_bit
    if len(normalized) == 1 and 'a' <= normalized <= 'z':
        return 'key', 0x04 + ord(normalized) - ord('a')
    if len(normalized) == 1 and normalized.isdigit():
        if normalized == '0':
            return 'key', 0x27
        return 'key', 0x1E + int(normalized) - 1
    named_usage = _NAMED_KEY_USAGES.get(normalized)
    if named_usage is not None:
        return 'key', named_usage
    if len(normalized) >= 2 and normalized[0] == 'f' and normalized[1:].isdigit():
        function_key = int(normalized[1:])
        if 1 <= function_key <= 12:
            return 'key', 0x3A + function_key - 1
    if (
        normalized.startswith('numpad_')
        and len(normalized) == 8
        and normalized[7].isdigit()
    ):
        numpad_digit = int(normalized[7])
        if numpad_digit == 0:
            return 'key', 0x62
        return 'key', 0x59 + numpad_digit - 1
    raise ValueError(f'不支持的 macOS 虚拟键盘按键：{key}')


class HelperStartupUnconfirmed(RuntimeError):
    """Preserve the exact helper when constructor-owned teardown was not proven."""

    def __init__(self, helper: MacVirtualHIDMouse) -> None:
        super().__init__('Startup helper teardown is unconfirmed')
        self.helper = helper


class MacVirtualHIDMouse:
    """通过 Karabiner 虚拟 HID 发送鼠标和键盘输入。"""

    READY_TIMEOUT: float = 12
    RESPONSE_TIMEOUT: float = 10
    CLOSE_TIMEOUT: float = 5

    def __init__(self) -> None:
        self._diagnostic_facts: list[tuple[str, str, int, int, int]] = []
        self._diagnostic_started = monotonic()
        self._diagnostic_event("startup", "begin")
        project_dir = Path(__file__).resolve().parents[4]
        client_path = project_dir / '.install' / 'macos-vhid' / 'vhid-click-client'
        if not client_path.is_file():
            self._diagnostic_event("first_failure", "helper_missing")
            raise FileNotFoundError(
                f'找不到虚拟 HID 点击客户端：{client_path}。'
                '请先双击仓库根目录的启动一条龙.command'
            )

        try:
            guard_bound_native_write()
        except Exception:
            self._diagnostic_event("first_failure", "guard_pre_ready")
            raise
        try:
            self._process = subprocess.Popen(
                ['/usr/bin/sudo', '-n', str(client_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                # EOF must never flush any buffered part of a failed command.
                bufsize=0,
                encoding='utf-8',
                errors='replace',
            )
        except Exception:
            self._diagnostic_event("first_failure", "spawn_failure")
            raise
        self._diagnostic_event("startup", "spawned")
        self._lock = threading.Lock()
        self._pipe_retired: bool = False
        response = None
        try:
            response = self._read_line(self.READY_TIMEOUT)
            classification = ("ready" if response == "READY" else
                              "sudo_auth_rejected" if "password is required" in response.lower() else
                              "sudo_exec_failure_signature" if response.startswith("sudo: unable to execute ") else
                              "native_error" if response.startswith("ERROR ") else "unexpected_reply")
            self._diagnostic_event("startup" if response == "READY" else "first_failure", classification)
            if response != 'READY':
                if 'password is required' in response.lower():
                    raise RuntimeError(
                        '启动虚拟 HID 客户端需要管理员授权；'
                        '请通过启动一条龙.command 重新启动并完成一次密码验证'
                    )
                raise RuntimeError(response.removeprefix('ERROR ').strip() or
                                   '虚拟鼠标设备未就绪')
            try:
                guard_bound_native_write()
            except Exception:
                self._diagnostic_event("first_failure", "guard_post_ready")
                raise
            self._diagnostic_flush()
        except Exception as startup_error:
            if response is None:
                self._diagnostic_event("first_failure", "timeout" if isinstance(startup_error, TimeoutError) else
                                       "eof" if getattr(self, "_diagnostic_eof", False) else "read_failure")
            startup_status = None
            if pending_start_resources() is None and response != 'READY':
                startup_status = self._process.poll()
                self._diagnostic_event("cleanup", "poll", startup_status)
            if startup_status is not None:
                if self._process.stdin is not None:
                    self._process.stdin.close()
                if self._process.stdout is not None:
                    self._process.stdout.close()
                self._diagnostic_event("cleanup", "pipes_closed")
                self._diagnostic_flush()
                raise
            try:
                self.close()
            except (OSError, RuntimeError, TimeoutError) as cleanup_error:
                raise HelperStartupUnconfirmed(self) from cleanup_error
            raise

    def _diagnostic_event(self, phase: str, outcome: str, status: int | None = None) -> None:
        """Log only fixed classifications and already observed process facts."""
        if not hasattr(self, "_diagnostic_started"):
            return
        process = getattr(self, "_process", None)
        pid = getattr(process, "pid", None)
        elapsed = min(2147483647, max(0, int((monotonic() - self._diagnostic_started) * 1000)))
        if len(self._diagnostic_facts) < 64:
            self._diagnostic_facts.append((phase, outcome, pid if type(pid) is int else -1, elapsed,
                                           status if type(status) is int else -2147483648))
        if outcome in ("helper_missing", "guard_pre_ready", "spawn_failure", "unconfirmed"):
            self._diagnostic_flush()

    def _diagnostic_flush(self) -> None:
        facts = getattr(self, "_diagnostic_facts", [])
        self._diagnostic_facts = []
        with suppress(Exception):
            for phase, outcome, pid, elapsed, status in facts:
                log.info(
                    "hid_startup phase=%s outcome=%s route=sudo_n parent_pid=%d pid=%d elapsed_ms=%d status=%d",
                    phase, outcome, os.getpid(), pid, elapsed, status,
                )

    def enroll_run_input(self, owner: RunInputAdmission, token: RunInputToken, *, blocking: bool = True) -> None:
        """Bind this concrete helper to one run; no helper is created here."""
        if not self._lock.acquire(blocking=blocking):
            raise RunInputRejected('The helper is busy')
        try:
            existing = getattr(self, '_run_input_binding', None)
            if existing is not None and (existing[0] is not owner or existing[1] is not token):
                raise RunInputRejected('The helper already belongs to another input run')
            if not owner.enroll_device(token, self):
                raise RunInputRejected('Cannot enroll a closed or superseded run')
            self._run_input_binding = (owner, token)
        finally:
            self._lock.release()

    def retire_run_input(self, owner: RunInputAdmission, token: RunInputToken) -> None:
        with self._lock:
            existing = getattr(self, '_run_input_binding', None)
            if (existing is None or existing[0] is not owner or existing[1] is not token
                    or not owner.retire_device(token, self)):
                raise RunInputRejected('The helper run is not ready for retirement')
            self._run_input_binding = None
            self._run_input_holds = {}

    def cancel_run_input(self, owner: RunInputAdmission, token: RunInputToken) -> None:
        with self._lock:
            existing = getattr(self, '_run_input_binding', None)
            if (existing is None or existing[0] is not owner or existing[1] is not token
                    or not owner.cancel_device(token, self)):
                raise RunInputRejected('The pending helper ownership does not match')
            self._run_input_binding = None

    def capture_run_hold(self, resource: str, *, action: object | None = None) -> RunInputHold | None:
        with self._lock:
            hold = getattr(self, '_run_input_holds', {}).get(resource)
            return (hold if hold is not None and hold._owner.owns_hold(hold)
                    and (action is None or hold._action is action) else None)

    def require_input_ready(self) -> None:
        """Check both devices without sending input or activating a window."""
        self._send_raw_command('ready', 'Virtual HID devices are not ready')

    def is_running(self) -> bool:
        """Return whether this helper can still accept commands."""
        return not self._pipe_retired and self._process.poll() is None

    def click(self, press_time: float = 0.1, button: str = 'left') -> None:
        """发送一次鼠标点击。"""
        duration_ms = min(60000, max(1, round(press_time * 1000)))
        self._send_command('click', button, duration_ms)

    def press(self, button: str = 'left') -> None:
        """按住鼠标按键。"""
        self._send_command('press', button, 0)

    def release(self, button: str = 'left') -> None:
        """释放鼠标按键。"""
        self._send_command('release', button, 0)

    def move_relative(self, dx: int, dy: int) -> None:
        """通过虚拟 HID 发送相对鼠标移动（自动拆分超过单次 HID 报告范围的位移）。"""
        rem_x = round(dx)
        rem_y = round(dy)
        if rem_x == 0 and rem_y == 0:
            return
        while rem_x != 0 or rem_y != 0:
            step_x = max(-127, min(127, rem_x))
            step_y = max(-127, min(127, rem_y))
            self._send_raw_command(f'move {step_x} {step_y}', '虚拟 HID 鼠标移动失败')
            rem_x -= step_x
            rem_y -= step_y

    def scroll(self, vertical: int, horizontal: int = 0) -> None:
        """通过虚拟 HID 发送滚轮事件。"""
        rem_v = round(vertical)
        rem_h = round(horizontal)
        if rem_v == 0 and rem_h == 0:
            return
        while rem_v != 0 or rem_h != 0:
            step_v = max(-127, min(127, rem_v))
            step_h = max(-127, min(127, rem_h))
            self._send_raw_command(f'wheel {step_v} {step_h}', '虚拟 HID 鼠标滚轮操作失败')
            rem_v -= step_v
            rem_h -= step_h

    def nudge_cursor(self) -> None:
        """在当前光标位置发送微小 HID 相对位移并归位，使 PlayCover 同步当前光标位置。"""
        trace = current_mouse_cursor_trace()
        self.move_relative(-1, 0)
        if trace is not None:
            trace.mark('nudge_left_ack')
        self.move_relative(1, 0)
        if trace is not None:
            trace.mark('nudge_right_ack')

    def key_down(self, usage: int) -> None:
        """按住一个普通键。usage 是 HID 键盘用法，不是修饰键位。"""
        self._send_keyboard_command(f'key down {usage}', 0)

    def key_up(self, usage: int) -> None:
        """松开一个普通键。"""
        self._send_keyboard_command(f'key up {usage}', 0, release=True)

    def key_tap(self, usage: int, press_time: float) -> None:
        """点按一个普通键。"""
        duration_ms = min(60000, max(1, round(press_time * 1000)))
        self._send_keyboard_command(f'key tap {usage} {duration_ms}', duration_ms)

    def modifier_down(self, bit: int) -> None:
        """按住修饰键。bit 是报告里的单个修饰键位。"""
        self._send_keyboard_command(f'mod down {bit}', 0)

    def modifier_up(self, bit: int) -> None:
        """松开修饰键。"""
        self._send_keyboard_command(f'mod up {bit}', 0, release=True)

    def modifier_tap(self, bit: int, press_time: float) -> None:
        """点按修饰键。"""
        duration_ms = min(60000, max(1, round(press_time * 1000)))
        self._send_keyboard_command(f'mod tap {bit} {duration_ms}', duration_ms)

    def _send_keyboard_command(self, line: str, duration_ms: int, *, release: bool = False) -> None:
        timeout = max(self.RESPONSE_TIMEOUT, duration_ms / 1000 + 5)
        self._send_raw_command(line, '虚拟 HID 键盘操作失败', timeout, release=release)

    def _send_raw_command(
        self, line: str, error_msg: str, timeout: float | None = None, *, release: bool = False,
    ) -> None:
        with self._lock:
            managed = getattr(self, '_run_input_binding', None)
            parts = line.split()
            if managed is None and release:
                reject_unmanaged_run_release()
            resource = f'{parts[0]}:{parts[2]}' if len(parts) == 3 and parts[0] in ('key', 'mod') else None
            if managed is not None and not release:
                require_run_input(*managed)
            if managed is not None and release:
                if resource is None or parts[1] != 'up':
                    raise RunInputRejected('Unsupported managed release')
                release_scope = reserve_managed_release(*managed, self, resource)
            else:
                release_scope = nullcontext(True)
            with release_scope as should_send:
                if not should_send:
                    return
                try:
                    stdin = self._command_pipe_locked(release=release)
                except BaseException:
                    mark_bound_device_uncertain()
                    raise
                if stdin is None:
                    if managed is not None and release:
                        raise RuntimeError('Managed release was not acknowledged')
                    return
                with nullcontext() if release else reserve_run_input(device_uncertain_on_error=True) as lease:
                    holding = managed is not None and resource is not None and parts[1] == 'down'
                    hold = managed[0].begin_hold(lease, self, resource) if holding and lease is not None else None
                    if holding and hold is None:
                        if not managed[0].is_open(managed[1]):
                            raise RunInputRevoked('The input run is no longer open')
                        raise RunInputRejected('The managed key is already held or unavailable')
                    if hold is not None:
                        if not hasattr(self, '_run_input_holds'):
                            self._run_input_holds: dict[str, RunInputHold] = {}
                        self._run_input_holds[resource] = hold
                    try:
                        response = self._exchange_locked(stdin, line, self.RESPONSE_TIMEOUT if timeout is None else timeout)
                        if response != 'OK':
                            raise RunInputNativeRejected(response.removeprefix('ERROR ').strip() or error_msg)
                        if managed is not None and release:
                            acknowledge_managed_release(*managed, self, resource)
                    except RunInputPrewriteRejected:
                        if hold is not None:
                            managed[0].reject_hold(hold)
                        raise
                    except RunInputNativeRejected:
                        if hold is not None:
                            managed[0].reject_hold(hold)
                        raise
                    except BaseException:
                        if hold is not None:
                            managed[0].finish_hold(hold, confirmed=False)
                        raise
                    else:
                        if hold is not None:
                            managed[0].finish_hold(hold, confirmed=True)

    def _command_pipe_locked(self, *, release: bool) -> TextIO | None:
        if self._pipe_retired:
            if release:
                # EOF releases all inputs on the original device.
                self._finish_retired_locked()
                return None
            raise RuntimeError('The virtual HID command pipe is retired')
        if self._process.poll() is not None:
            raise RuntimeError('虚拟 HID 点击客户端已退出')
        if self._process.stdin is None:
            raise RuntimeError('虚拟 HID 点击客户端输入通道不可用')
        return self._process.stdin

    def _exchange_locked(
        self, stdin: TextIO, line: str, timeout: float, click_trace: MouseClickTrace | None = None,
    ) -> str:
        guard_bound_native_write()
        try:
            command = f'{line}\n'
            if stdin.write(command) != len(command):
                raise OSError('Incomplete write to the virtual HID helper')
            stdin.flush()
            if click_trace is not None:
                click_trace.written_at = time.time()
                click_trace.outcome = 'ack_unavailable'
            try:
                response = self._read_line(timeout)
            except TimeoutError:
                if click_trace is not None:
                    click_trace.outcome = 'ack_timeout'
                raise
            if click_trace is not None:
                click_trace.reply_at = time.time()
            if response == 'OK':
                if click_trace is not None:
                    click_trace.outcome = 'acknowledged'
            elif response.startswith('ERROR '):
                if click_trace is not None:
                    click_trace.outcome = 'helper_error'
            else:
                if click_trace is not None:
                    click_trace.outcome = 'unexpected_reply'
                raise RuntimeError('Unexpected virtual HID helper reply')
            return response
        except Exception:
            # The reply stream has no command IDs. Close only the write end so
            # a late reply can finish and the helper can release on stdin EOF.
            self._pipe_retired = True
            stdin.close()
            raise

    def _send_command(self, command: str, button: str, duration_ms: int) -> None:
        button_id = {'left': 1, 'right': 2, 'middle': 3}.get(button)
        if button_id is None:
            raise ValueError(f'不支持的 macOS 虚拟鼠标按键：{button}')

        submission = _submission.get() if command in ('click', 'press') else None
        trace = submission.cursor_trace if submission is not None else None
        click_trace = submission.click_trace if submission is not None and command == 'click' else None
        if trace is not None:
            trace.mark('waiting_for_hid')
        with self._lock:
            if trace is not None:
                trace.mark('hid_locked')
            managed = getattr(self, '_run_input_binding', None)
            resource = f'mouse:{button_id}'
            if managed is None and command == 'release':
                reject_unmanaged_run_release()
            if managed is not None and command != 'release':
                require_run_input(*managed)
            if managed is not None and command == 'release':
                release_scope = reserve_managed_release(*managed, self, resource)
            else:
                release_scope = nullcontext(True)
            with release_scope as should_send:
                if not should_send:
                    return
                try:
                    stdin = self._command_pipe_locked(release=command == 'release')
                except BaseException:
                    mark_bound_device_uncertain()
                    raise
                if stdin is None:
                    if managed is not None and command == 'release':
                        raise RuntimeError('Managed release was not acknowledged')
                    return
                if submission is not None:
                    submission.submitted_at = None
                    if submission.prepare is not None:
                        submission.prepare()
                    submission.check()
                    submitted_at = time.time()
                    submission.unconfirmed_press_mouse = self if command == 'press' else None
                with nullcontext() if command == 'release' else reserve_run_input(device_uncertain_on_error=True) as lease:
                    holding = managed is not None and command == 'press'
                    hold = managed[0].begin_hold(lease, self, resource) if holding and lease is not None else None
                    if holding and hold is None:
                        if not managed[0].is_open(managed[1]):
                            raise RunInputRevoked('The input run is no longer open')
                        raise RunInputRejected('The managed mouse button is already held or unavailable')
                    if hold is not None:
                        if not hasattr(self, '_run_input_holds'):
                            self._run_input_holds: dict[str, RunInputHold] = {}
                        self._run_input_holds[resource] = hold
                    try:
                        if trace is not None:
                            trace.mark('write_attempt')
                        if click_trace is not None:
                            click_trace.outcome = 'write_failed'
                            click_trace.write_attempted_at = submitted_at
                        timeout = max(self.RESPONSE_TIMEOUT, duration_ms / 1000 + 5)
                        response = self._exchange_locked(stdin, f'{command} {button_id} {duration_ms}', timeout, click_trace)
                        if submission is not None:
                            submission.unconfirmed_press_mouse = None
                        if response != 'OK':
                            raise RunInputNativeRejected(response.removeprefix('ERROR ').strip() or
                                                       '虚拟 HID 鼠标操作失败')
                        if managed is not None and command == 'release':
                            acknowledge_managed_release(*managed, self, resource)
                    except RunInputPrewriteRejected:
                        if hold is not None:
                            managed[0].reject_hold(hold)
                        raise
                    except RunInputNativeRejected:
                        if hold is not None:
                            managed[0].reject_hold(hold)
                        raise
                    except BaseException:
                        if hold is not None:
                            managed[0].finish_hold(hold, confirmed=False)
                        raise
                    else:
                        if hold is not None:
                            managed[0].finish_hold(hold, confirmed=True)
                    if submission is not None:
                        submission.unconfirmed_press_mouse = None
                        submission.submitted_at = submitted_at
                    if trace is not None:
                        trace.mark('click_ack')

    def close(self) -> None:
        """Preserve handshake behavior and publish facts after releasing the lock."""
        self._diagnostic_close_failure = "close_failure"
        try:
            self._close_protocol()
        except BaseException:
            self._diagnostic_event("cleanup_failure", getattr(self, "_diagnostic_close_failure", "close_failure"))
            self._diagnostic_event("cleanup", "unconfirmed")
            raise
        finally:
            self._diagnostic_flush()

    def _close_protocol(self) -> None:
        """CLOSED and clean exit do not independently prove physical neutrality."""
        process = getattr(self, '_process', None)
        if process is None:
            return
        with self._lock:
            if getattr(self, '_closed', False):
                return
            if self._pipe_retired:
                self._finish_retired_locked()
                return
            close_status = process.poll()
            self._diagnostic_event("cleanup", "poll", close_status)
            if close_status is not None:
                self._diagnostic_close_failure = "already_exited"
                repeat_status = process.poll()
                self._diagnostic_event("cleanup", "poll", repeat_status)
                raise RuntimeError(f'Virtual HID helper exited before closure ({repeat_status})')
            if process.stdin is None:
                self._diagnostic_close_failure = "input_unavailable"
                raise RuntimeError('Virtual HID helper input is unavailable')
            try:
                self._diagnostic_event("cleanup", "quit_attempt")
                if process.stdin.write('quit\n') != 5:
                    raise OSError('Incomplete virtual HID quit command')
                process.stdin.flush()
                self._diagnostic_event("cleanup", "quit_flushed")
                self._finish_close_locked(allow_late_reply=False)
            except BaseException:
                self._pipe_retired = True
                process.stdin.close()
                raise

    def _finish_retired_locked(self) -> None:
        """Drain an uncertain command reply before checking peer closure."""
        process = self._process
        if process.stdin is not None:
            process.stdin.close()
        if getattr(self, '_protocol_corrupt', False):
            raise RuntimeError('Virtual HID shutdown cannot be confirmed after a partial reply')
        self._finish_close_locked(allow_late_reply=True)

    def _finish_close_locked(self, *, allow_late_reply: bool) -> None:
        process = self._process
        deadline = monotonic() + self.CLOSE_TIMEOUT
        if not getattr(self, '_close_acknowledged', False):
            reply = self._read_line(max(0, deadline - monotonic()))
            if allow_late_reply and (reply == 'OK' or reply.startswith('ERROR ')):
                reply = self._read_line(max(0, deadline - monotonic()))
            if reply != 'CLOSED':
                self._diagnostic_close_failure = "closure_reply_rejected"
                self._protocol_corrupt = True
                raise RuntimeError(f'Virtual HID helper closure was not confirmed: {reply}')
            self._diagnostic_event("cleanup", "closed_reply")
            self._close_acknowledged = True
        try:
            return_code = process.wait(timeout=max(0, deadline - monotonic()))
        except subprocess.TimeoutExpired as exc:
            self._diagnostic_close_failure = "wait_timeout"
            self._diagnostic_event("cleanup", "wait_timeout")
            raise TimeoutError('Virtual HID helper did not exit after closure') from exc
        self._diagnostic_event("cleanup", "reaped", return_code)
        if return_code != 0:
            self._diagnostic_close_failure = "nonzero_exit"
            raise RuntimeError(f'Virtual HID helper exited without clean shutdown ({return_code})')
        self._closed = True
        self._diagnostic_event("cleanup", "closure_confirmed")
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()
        self._diagnostic_event("cleanup", "pipes_closed")

    def _read_line(self, timeout: float) -> str:
        stdout = self._process.stdout
        if stdout is None:
            raise RuntimeError('虚拟 HID 点击客户端输出通道不可用')

        deadline = monotonic() + timeout
        line = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    if line:
                        self._protocol_corrupt = True
                    raise TimeoutError('等待虚拟 HID 点击客户端响应超时')
                if monotonic() >= deadline:
                    self._protocol_corrupt = True
                    raise TimeoutError('Native helper reply exceeded its absolute deadline')
                chunk = os.read(stdout.fileno(), 1)
                if not chunk:
                    self._diagnostic_eof = True
                    self._diagnostic_event("protocol", "eof")
                    if line:
                        self._protocol_corrupt = True
                    eof_status = self._process.poll()
                    self._diagnostic_event("protocol", "eof_poll", eof_status)
                    raise RuntimeError(f'虚拟 HID 点击客户端意外退出，退出码：{eof_status}')
                line.extend(chunk)
                if b'\n' in chunk:
                    if monotonic() >= deadline:
                        self._protocol_corrupt = True
                        raise TimeoutError('Native helper final byte exceeded its absolute deadline')
                    reply, _, trailing = line.partition(b'\n')
                    if trailing:
                        raise RuntimeError('Unexpected data after a virtual HID helper reply')
                    return reply.decode('utf-8', errors='replace').strip()
