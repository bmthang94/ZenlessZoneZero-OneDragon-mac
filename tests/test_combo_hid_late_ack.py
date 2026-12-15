"""Exercise command retirement with real anonymous pipes and no HID process."""

from __future__ import annotations

import io
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import MethodType
from typing import TYPE_CHECKING

import pytest
from test_combo_playcover_prompts import automatic as automatic
from test_combo_playcover_prompts import replay as replay
from test_combo_switch_confirmation import frame
from test_combo_touch import SPECIAL

from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.controller import pc_controller_base
from one_dragon.base.controller.macos_vhid import (
    MacVirtualHIDMouse,
    observe_mouse_input,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from test_combo_hid_submission import Pipe
    from test_combo_touch import Trace

    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator


class Helper:
    """Model one helper with an EOF shutdown and independent command/reply pipes."""

    def __init__(self) -> None:
        command_read, command_write = os.pipe()
        reply_read, reply_write = os.pipe()
        self.commands_in = os.fdopen(command_read, 'rb', buffering=0)
        self._commands_out = io.TextIOWrapper(
            os.fdopen(command_write, 'wb', buffering=0), encoding='ascii', write_through=True,
        )
        self.stdout = os.fdopen(reply_read, 'rb', buffering=0)
        self.replies = os.fdopen(reply_write, 'wb', buffering=0)
        self.commands: list[str] = []
        self.held: set[str] = set()
        self.released: set[str] = set()
        self.return_code: int | None = None
        self.exit_code = 0
        self.can_exit = True
        self.on_write: Callable[[str], None] = self.respond
        self.stdin = self
        self.mouse = object.__new__(MacVirtualHIDMouse)
        self.mouse._process = self
        self.mouse._pipe_retired = False
        self.mouse._lock = Lock()
        self.mouse._read_line = lambda timeout: MacVirtualHIDMouse._read_line(self.mouse, min(timeout, .06))

    def write(self, line: str) -> int:
        self._commands_out.write(line)
        received = self.commands_in.read(len(line)).decode('ascii')
        assert received == line
        self.commands.append(received.strip())
        self.on_write(received.strip())
        return len(line)

    def respond(self, line: str) -> None:
        self.replies.write(b'OK\n')

    def flush(self) -> None:
        self._commands_out.flush()

    def close(self) -> None:
        if not self._commands_out.closed:
            self._commands_out.close()
            if not self.replies.closed:
                self.replies.write(b'CLOSED\n')

    def poll(self) -> int | None:
        return self.return_code

    def wait(self, timeout: float) -> int:
        if self.return_code is None:
            if not self.can_exit:
                raise subprocess.TimeoutExpired('fake HID helper', timeout)
            assert self._commands_out.closed
            assert self.commands_in.read() == b''
            if self.exit_code == 0:
                self.released.update(self.held)
                self.held.clear()
            self.return_code = self.exit_code
        return self.return_code


@pytest.fixture
def helpers() -> Iterator[Callable[[], Helper]]:
    clients: list[Helper] = []

    def start() -> Helper:
        client = Helper()
        clients.append(client)
        return client

    try:
        yield start
    finally:
        for client in clients:
            for stream in (client._commands_out, client.commands_in, client.stdout, client.replies):
                stream.close()


def use_controller_cache(
    trace: Trace, patch: pytest.MonkeyPatch, original: Helper, factory: Callable[[], MacVirtualHIDMouse],
) -> None:
    controller = trace.controller
    patch.setattr(controller, '_mac_virtual_hid_mouse', original.mouse)
    patch.setattr(controller, '_get_mac_virtual_hid_mouse', MethodType(
        pc_controller_base.PcControllerBase._get_mac_virtual_hid_mouse, controller,
    ))
    patch.setattr(pc_controller_base, 'MacVirtualHIDMouse', factory)


@pytest.mark.parametrize('trace_enabled', [False, True])
@pytest.mark.parametrize('ack_b', [False, True], ids=['missing-b-ack', 'fresh-b-ack'])
def test_late_special_reply_cannot_confirm_moves_or_click(
    replay: tuple[Trace, Pipe], automatic: AutoBattleOperator, helpers: Callable[[], Helper],
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, trace_enabled: bool, ack_b: bool,
) -> None:
    trace, _ = replay
    monkeypatch.setenv('OD_PLAYCOVER_TRACE', '1' if trace_enabled else '0')
    first = helpers()
    first.on_write = lambda line: first.respond(line) if line.startswith('move ') else None
    replacements: list[Helper] = []

    def replace() -> MacVirtualHIDMouse:
        assert first.poll() == 0 and first.stdout.closed
        second = helpers()
        if not ack_b:
            second.on_write = lambda line: second.respond(line) if line.startswith('move ') else None
        replacements.append(second)
        return second.mouse

    use_controller_cache(trace, monkeypatch, first, replace)
    service = trace.battle.state_record_service
    now = frame(trace, 2)
    service.update_state(StateRecord('维琳娜-风华', now, 0))
    with automatic._task_lock:
        info, miss = automatic._match_scene(automatic.normal_scene, now + .001)
        assert info is not None and not miss and 'Build first Windbloom stage' in info.expr_display
        run = automatic._start_task(info, id(automatic.normal_scene), now + .001)
    assert run.result(timeout=3)
    commands = ['move -1 0', 'move 1 0', 'click 1 100']
    assert first.commands == commands and not first.mouse.is_running()
    attack = service.get_state_recorder(SPECIAL)
    assert attack.last_record_time <= 0
    assert service.get_state_recorder('自定义-First EX attempted').last_record_time > 0
    now = frame(trace, 2)
    service.update_state(StateRecord('维琳娜-风华', now, 0))
    assert automatic.normal_scene.match_execution(now + .001) is None

    # Deliver A's late reply to the old FD. A separate requested tap B must
    # use a new pipe and gets a state only if that pipe replies to B itself.
    first.replies.write(b'OK\n')
    tap = trace.battle.atomic_op_factory.get_atomic_op(OperationDef({'op_name': SPECIAL}))
    assert OperationExecutor([tap], time.time()).run_async().result(timeout=3)
    assert len(replacements) == 1 and replacements[0].commands == commands
    assert first.commands == commands
    assert (attack.last_record_time > 0) is ack_b

    events = [line for line in caplog.messages if line.startswith('PlayCover trace special_tap_result ')]
    if trace_enabled:
        assert len(events) == 2
        assert "outcome='ack_timeout'" in events[0]
        result = 'acknowledged' if ack_b else 'ack_timeout'
        assert f"outcome='{result}'" in events[1]
        assert events[0].split()[3] != events[1].split()[3]
    else:
        assert not events


@pytest.mark.parametrize('raw', [False, True], ids=['click', 'raw'])
@pytest.mark.parametrize('failure', ['timeout', 'partial', 'eof', 'truncated', 'unexpected', 'write', 'short', 'flush'])
def test_uncertain_exchange_retires_both_command_paths(
    helpers: Callable[[], Helper], monkeypatch: pytest.MonkeyPatch, failure: str, raw: bool,
) -> None:
    client = helpers()
    mouse = client.mouse

    def disrupt(line: str) -> None:
        if failure in ('partial', 'truncated'):
            client.replies.write(b'OK')
        if failure in ('eof', 'truncated'):
            client.replies.close()
        if failure == 'unexpected':
            client.replies.write(b'UNRELATED\n')
        if failure == 'write':
            raise BrokenPipeError('injected uncertain write')

    def fail_flush() -> None:
        raise BrokenPipeError('injected uncertain flush')

    def short_write(line: str) -> int:
        return original_write(line) - 1

    client.on_write = disrupt
    original_write = client.write
    if failure == 'flush':
        monkeypatch.setattr(client, 'flush', fail_flush)
    elif failure == 'short':
        monkeypatch.setattr(client, 'write', short_write)
    send = mouse.nudge_cursor if raw else mouse.click
    with pytest.raises((RuntimeError, OSError)):
        send()
    assert not mouse.is_running() and client._commands_out.closed
    assert client.commands == (['move -1 0'] if raw else ['click 1 100'])
    with pytest.raises(RuntimeError, match='pipe is retired'):
        mouse.click()
    with pytest.raises(RuntimeError, match='pipe is retired'):
        mouse.nudge_cursor()
    assert len(client.commands) == 1
    if failure in ('partial', 'eof', 'truncated'):
        with pytest.raises((RuntimeError, TimeoutError)):
            mouse.close()
    else:
        mouse.close()
        assert client.poll() == 0


def test_valid_error_and_stop_before_write_keep_session(helpers: Callable[[], Helper]) -> None:
    client = helpers()
    mouse = client.mouse

    def stopped() -> None:
        raise RuntimeError('stopped before write')

    with observe_mouse_input(stopped), pytest.raises(RuntimeError, match='stopped before write'):
        mouse.click()
    assert mouse.is_running() and not client.commands
    client.on_write = lambda _: client.replies.write(b'ERROR denied\n')
    with pytest.raises(RuntimeError, match='denied'):
        mouse.nudge_cursor()
    with pytest.raises(RuntimeError, match='denied'):
        mouse.click()
    assert mouse.is_running()
    client.on_write = client.respond
    mouse.nudge_cursor()
    mouse.click()
    assert client.commands == ['move -1 0', 'click 1 100', 'move -1 0', 'move 1 0', 'click 1 100']


def test_queued_command_stays_on_retired_handle(helpers: Callable[[], Helper]) -> None:
    client = helpers()
    sent, resume, waiting = Event(), Event(), Event()

    def no_ack(line: str) -> None:
        sent.set()
        assert resume.wait(2)

    def queued() -> None:
        waiting.set()
        client.mouse.nudge_cursor()

    client.on_write = no_ack
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.mouse.click)
        try:
            assert sent.wait(2)
            second = pool.submit(queued)
            assert waiting.wait(2)
        finally:
            resume.set()
        with pytest.raises(TimeoutError):
            first.result(3)
        with pytest.raises(RuntimeError, match='pipe is retired'):
            second.result(3)
    assert client.commands == ['click 1 100']


@pytest.mark.parametrize('shutdown', ['slow', 'unclean'])
def test_replacement_waits_for_clean_release_and_is_shared(
    replay: tuple[Trace, Pipe], helpers: Callable[[], Helper],
    monkeypatch: pytest.MonkeyPatch, shutdown: str,
) -> None:
    trace, _ = replay
    original = helpers()
    mouse = original.mouse
    started: list[Helper] = []

    def replace() -> MacVirtualHIDMouse:
        assert original.poll() == 0 and original.released == {'key', 'modifier', 'mouse'}
        started.append(helpers())
        return started[-1].mouse

    use_controller_cache(trace, monkeypatch, original, replace)
    mouse.key_down(4)
    mouse.modifier_down(2)
    mouse.press()
    original.held.update(('key', 'modifier', 'mouse'))
    original.on_write = lambda _: None
    with pytest.raises(TimeoutError):
        mouse.move_relative(20, 0)
    original.can_exit = shutdown != 'slow'
    original.exit_code = 23 if shutdown == 'unclean' else 0
    fetch = trace.controller._get_mac_virtual_hid_mouse
    with pytest.raises((RuntimeError, TimeoutError)):
        fetch()
    assert not started and trace.controller._mac_virtual_hid_mouse is mouse
    assert original.held == {'key', 'modifier', 'mouse'}
    if shutdown == 'unclean':
        with pytest.raises(RuntimeError, match='without clean shutdown'):
            mouse.release()
        with pytest.raises(RuntimeError, match='without clean shutdown'):
            fetch()
        return

    original.can_exit = True
    with ThreadPoolExecutor(max_workers=3) as pool:
        old_cleanup = pool.submit(mouse.release)
        owners = [pool.submit(fetch) for _ in range(2)]
        old_cleanup.result(3)
        new = [call.result(3) for call in owners]
    mouse.key_up(4)
    mouse.modifier_up(2)
    assert len(started) == 1 and new == [started[0].mouse] * 2
    assert original.commands == ['key down 4', 'mod down 2', 'press 1 0', 'move 20 0']
    assert original.held == set() and original.stdout.closed
    new[0].press()
    new[0].release()
    assert started[0].commands == ['press 1 0', 'release 1 0']
