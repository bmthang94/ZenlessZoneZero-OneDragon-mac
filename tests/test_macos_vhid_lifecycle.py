"""Exercise HID lifecycle against isolated subprocess pipes, without a device."""

import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from one_dragon.base.controller import pc_controller_base
from one_dragon.base.controller.macos_vhid import MacVirtualHIDMouse

SCRIPT = r'''
import sys, time
mode = sys.argv[1]
for line in sys.stdin:
    command = line.strip()
    if command == 'ready':
        print('ERROR Keyboard and pointing devices are not both ready' if mode == 'not-ready' else 'OK', flush=True)
    elif command == 'quit':
        if mode == 'timeout':
            time.sleep(2)
        elif mode == 'eof':
            sys.exit(0)
        elif mode == 'bad':
            print('OK', flush=True)
        elif mode == 'error':
            print('ERROR disconnected', flush=True)
        else:
            print('CLOSED', flush=True)
            if mode == 'nonzero':
                sys.exit(7)
        sys.exit(0)
    else:
        print('OK', flush=True)
print('CLOSED', flush=True)
'''


@pytest.fixture
def helper():
    processes = []

    def make(mode: str = 'normal') -> MacVirtualHIDMouse:
        process = subprocess.Popen(
            [sys.executable, '-u', '-c', SCRIPT, mode],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=0,
        )
        processes.append(process)
        mouse = object.__new__(MacVirtualHIDMouse)
        mouse._process = process
        mouse._lock = threading.Lock()
        mouse._pipe_retired = False
        mouse.CLOSE_TIMEOUT = 0.2
        return mouse

    yield make
    for process in processes:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=3)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


@pytest.mark.parametrize('mode', ['normal', 'not-ready'])
def test_readiness_checks_both_devices_without_game_input(helper, mode: str) -> None:
    mouse = helper(mode)
    if mode == 'not-ready':
        with pytest.raises(RuntimeError, match='not both ready'):
            mouse.require_input_ready()
    else:
        mouse.require_input_ready()
    mouse.close()
    mouse.close()


@pytest.mark.parametrize('mode, error', [
    ('timeout', TimeoutError), ('eof', RuntimeError), ('bad', RuntimeError),
    ('error', RuntimeError), ('nonzero', RuntimeError),
])
def test_close_rejects_unconfirmed_or_failed_shutdown(helper, mode: str, error: type[Exception]) -> None:
    with pytest.raises(error):
        helper(mode).close()


def test_retired_pipe_drains_late_reply_before_closure(helper) -> None:
    mouse = helper()
    mouse._process.stdin.write('move 1 0\n')
    mouse._process.stdin.flush()
    mouse._pipe_retired = True
    mouse.close()
    assert mouse._closed


def test_cancelled_close_can_be_drained(helper, monkeypatch: pytest.MonkeyPatch) -> None:
    mouse = helper()
    read_line = mouse._read_line

    def cancel(timeout: float) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(mouse, '_read_line', cancel)
    with pytest.raises(KeyboardInterrupt):
        mouse.close()
    assert mouse._pipe_retired
    monkeypatch.setattr(mouse, '_read_line', read_line)
    mouse.close()
    assert mouse._closed


def test_controller_preflight_and_shutdown_do_not_focus_or_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    events = []
    mouse = SimpleNamespace(
        is_running=lambda: True, require_input_ready=lambda: events.append('ready'),
        close=lambda: events.append('close'),
    )
    controller = object.__new__(pc_controller_base.PcControllerBase)
    controller._mac_virtual_hid_lock = threading.Lock()
    controller._mac_virtual_hid_mouse = mouse
    controller._mac_virtual_hid_closed = False
    controller._touch_held = True
    controller.btn_controller = SimpleNamespace(reset=lambda: events.append('reset'))
    controller.screenshot_controller = SimpleNamespace(cleanup=lambda: events.append('cleanup'))
    monkeypatch.setattr(pc_controller_base.sys, 'platform', 'darwin')
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', lambda: pytest.fail('unexpected spawn'))
    controller.preflight_input()
    controller.cleanup_after_app_shutdown()
    assert events == ['ready', 'reset', 'close', 'cleanup']
    with pytest.raises(RuntimeError, match='shutting down'):
        controller._get_mac_virtual_hid_mouse()


def test_preflighted_helper_loss_does_not_spawn_after_privilege_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    running = [True]
    mouse = SimpleNamespace(is_running=lambda: running[0], require_input_ready=lambda: None)
    controller = object.__new__(pc_controller_base.PcControllerBase)
    controller._mac_virtual_hid_lock = threading.Lock()
    controller._mac_virtual_hid_mouse = mouse
    controller._mac_virtual_hid_closed = False
    monkeypatch.setattr(pc_controller_base.sys, 'platform', 'darwin')
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', lambda: pytest.fail('unexpected spawn'))
    controller.preflight_input()
    assert controller._get_mac_virtual_hid_mouse() is mouse
    running[0] = False
    with pytest.raises(RuntimeError, match='preflighted'):
        controller._get_mac_virtual_hid_mouse()
