"""Subprocess-only native P3 fixture with a fake device and no desktop access."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from one_dragon.base.operation.application.application_run_context import ApplicationRunContext
from one_dragon.base.operation.one_dragon_context import OneDragonContext
from one_dragon.base.operation.run_input_admission import bind_run_input
from one_dragon_qt.view.app_run_interface import AppRunInterface, AppRunner
from zzz_od.gui.view.battle_assistant.battle_assistant_interface import BattleAssistantInterface
from test_managed_p3_scope import native_scope
from test_run_input_boundary import mouse_with_fake_pipe
from zzz_od.application.battle_assistant.auto_battle import auto_battle_app
from zzz_od.application.battle_assistant.auto_battle.auto_battle_app import AutoBattleApp


def main() -> None:
    root = Path(os.environ['FAKE_ROOT'])
    mode = os.environ['FAKE_MODE']
    patch = pytest.MonkeyPatch()
    fixture = native_scope.__wrapped__(root, patch)
    ctx, op, _ = next(fixture)
    battle = ctx.auto_battle_context
    ctx.current_instance_idx = 0
    ctx.run_context = ApplicationRunContext(ctx)
    ctx.battle_assistant_config = SimpleNamespace(auto_battle_config='Scope', use_merged_file=False,
                                                 auto_ultimate_enabled=False)
    ctx.dispatch_event = lambda *args: None
    controller = ctx.controller
    controller._mac_virtual_hid_lock = Lock()
    mouse, writes = mouse_with_fake_pipe()
    controller._mac_virtual_hid_mouse = mouse
    controller._mac_virtual_hid_closed = False
    controller._mac_virtual_hid_pinned = False
    controller._managed_run_input = None
    battle.agent_context.init_auto_op = lambda **kwargs: None
    battle.dodge_context.init_auto_op = lambda **kwargs: None
    battle.target_context.init_auto_op = lambda **kwargs: None
    battle.init_battle_context = lambda: None
    battle.start_context_async = lambda: None
    battle.prepare_verified_selection('Scope', lambda context, merged: op, guarded_p3=True)
    (root / 'marker').write_text(battle._verified_guarded_selection[1])
    auto_battle_app.capture_from_environment = lambda *args, **kwargs: None

    def cleanup() -> None:
        if mode == 'hung':
            Event().wait(8)
        mouse.release()

    battle.stop_context = cleanup

    def run_application(**kwargs: object) -> None:
        app = object.__new__(AutoBattleApp)
        app.ctx = ctx
        app._managed_start_request = kwargs['guarded_start']
        app._managed_requested = app._managed_started = app._managed_starting = False
        app._managed_trace = None
        app._end_chain_capture = lambda reason: None
        app.round_success = lambda status=None: SimpleNamespace(is_success=True, status=status)
        app.round_fail = lambda status=None: SimpleNamespace(is_success=False, status=status)
        assert app.load_op().is_success
        with bind_run_input(battle.input_admission, op._input_token):
            mouse.press()
        if mode == 'negative':
            mouse._read_line = lambda timeout: 'ERROR fake release failure'
        monitor = battle._managed_input_monitor[1]
        (root / 'started').touch()
        if mode in ('f10', 'ax'):
            while not (root / 'user-stop').exists():
                time.sleep(.01)
            if mode == 'ax':
                AppRunInterface._on_stop_clicked(SimpleNamespace(ctx=ctx))
            else:
                keyboard = SimpleNamespace(key_start_running='f9', key_stop_running='f10',
                                           run_context=ctx.run_context, dispatch_event=lambda *args: None)
                OneDragonContext._on_key_press(keyboard, 'f10')
        assert monitor.done.result(timeout=10)
        deadline = time.monotonic() + 4
        while not hasattr(battle, '_managed_drain_future') and time.monotonic() < deadline:
            time.sleep(.01)
        result = battle._managed_drain_future.result(timeout=10)
        (root / 'outcome').write_text(json.dumps({'confirmed': result, 'writes': writes}))
        os._exit(0)

    ctx.run_context.run_application = run_application
    runner = AppRunner(ctx)
    runner.start = runner.run
    (root / 'ready').touch()
    deadline = time.monotonic() + 12
    while not (root / 'clicked').exists() and time.monotonic() < deadline:
        time.sleep(.01)
    assert (root / 'clicked').exists()
    view = SimpleNamespace(ctx=ctx, app_id='auto_battle', app_runner=runner, _guarded_page_active=True, _guarded_epoch=0)
    view.guarded_target = lambda: BattleAssistantInterface.guarded_target(view)
    AppRunInterface.run_app(view)


if __name__ == '__main__':
    main()
