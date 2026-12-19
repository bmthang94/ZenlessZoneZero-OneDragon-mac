import json
import os
import socket
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from guarded_peer_fixture import acknowledge_fixture_peer

from one_dragon.base.controller.pc_screenshot.pil_screencapper import PilScreencapper
from one_dragon.base.operation.input_handoff import InputHandoff
from one_dragon.base.operation.guarded_start import GuardedStartPermit, GuardedStartRequest
from one_dragon.base.operation.run_input_admission import (
    RunInputRejected,
    bind_run_input,
)
from one_dragon.envs.env_config import ScreenshotMethodEnum
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.auto_battle import managed_p3_scope
from zzz_od.application.battle_assistant.combo_editor.team_generator import (
    compile_team_description,
    dump_preset_yaml,
    load_team_description,
)
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.controller.zzz_pc_controller import ZPcController


def guarded_request(tmp_path: Path) -> GuardedStartRequest:
    directory = tmp_path / 'start-permit'
    directory.mkdir(mode=0o700)
    GuardedStartPermit.arm(directory, os.getpid(), time.monotonic_ns() + 7_000_000_000)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, request.test_peer = socket.socketpair()
    request.channel.setblocking(False)
    request.channel_identity = (request.permit.pid, request.permit.session)
    if os.environ.get('OD_REMIELLE_GUARD_TRACE'):
        acknowledge_fixture_peer(request, Path(os.environ['OD_REMIELLE_GUARD_TRACE']))
    return request


@pytest.fixture
def native_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = Path('config/combo_teams/remielle_p3_rpv_depleted.combo.yml')
    preset = compile_team_description(load_team_description(source), check_touch=True)
    folder = tmp_path / 'config/auto_battle'
    folder.mkdir(parents=True)
    (folder / 'Scope.yml').write_text(dump_preset_yaml(preset), encoding='utf-8')
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    monkeypatch.setattr(managed_p3_scope, 'sys', SimpleNamespace(platform='darwin'))
    controller = object.__new__(ZPcController)
    controller.touch_ui_enabled = True
    pil = ScreenshotMethodEnum.PIL.value.value
    controller.screenshot_controller = SimpleNamespace(
        active_strategy_name=pil, strategies={pil: object.__new__(PilScreencapper)},
    )
    handoff = InputHandoff()
    with handoff.input(preflight=True):
        pass
    ctx = SimpleNamespace(controller=controller, is_playcover_touch_ui=True,
                          run_context=SimpleNamespace(input_handoff=None))
    battle = AutoBattleContext(ctx)
    ctx.auto_battle_context = battle
    op = AutoBattleOperator(battle, 'auto_battle', 'Scope', read_from_merged=False)
    op.init()
    yield ctx, op, handoff
    op.dispose()


def test_approved_p3_builds_expected_native_operations(native_scope) -> None:
    ctx, op, _ = native_scope
    managed_p3_scope.verify_managed_p3(ctx, op, verified_selection=True)
    assert (op.auto_lock_interval, op.auto_turn_interval, op.fallback_attack_enabled) == (0, 0, False)
    counts: Counter[str] = Counter()

    def walk(handler: object) -> None:
        for action in handler.op_list:
            counts[type(action).__name__] += 1
            assert not any(direction in action.op_name for direction in ('移动-前', '移动-后', '移动-左', '移动-右'))
        for child in handler.sub_handlers:
            walk(child)

    for scene in op.scenes:
        for handler in scene.handlers:
            walk(handler)
    assert sum(counts.values()) == 526
    assert counts['AtomicBtnCommon'] == 43
    assert counts['AtomicBtnQuickAssist'] == 27
    assert len(op.scenes) == 4


@pytest.mark.parametrize('change', ['selection', 'preset', 'lock', 'turn', 'fallback', 'controller', 'capture', 'handoff'])
def test_managed_scope_refuses_ineligible_inputs(native_scope, change: str) -> None:
    ctx, op, _ = native_scope
    selected = True
    if change == 'selection':
        selected = False
    elif change == 'preset':
        op._raw_data = {**op._raw_data, 'introduction': 'changed'}
    elif change == 'lock':
        op.auto_lock_interval = 1
    elif change == 'turn':
        op.auto_turn_interval = 1
    elif change == 'fallback':
        op.fallback_attack_enabled = True
    elif change == 'controller':
        ctx.controller = SimpleNamespace(touch_ui_enabled=True)
    elif change == 'capture':
        ctx.controller.screenshot_controller.active_strategy_name = None
    else:
        ctx.run_context.input_handoff = object()
    with pytest.raises(ValueError, match='Managed P3'):
        managed_p3_scope.verify_managed_p3(ctx, op, verified_selection=selected)


def test_managed_scope_refuses_optional_handoff_host(native_scope) -> None:
    ctx, op, handoff = native_scope
    ctx.run_context.input_handoff = handoff
    with pytest.raises(ValueError, match='handoff host'):
        managed_p3_scope.verify_managed_p3(ctx, op, verified_selection=True)


@pytest.mark.parametrize('end_mode', [
    'success', 'no_helper', 'cleanup_failure', 'helper_replaced', 'controller_replaced', 'helper_retired',
    'retirement_gate_failure', 'admission_retirement_failure', 'deferred_shutdown',
    'controller_handoff_error', 'admission_handoff_error', 'trace_close_failure', 'deferred_shutdown_failure',
])
def test_real_app_load_enables_only_verified_p3(
    native_scope, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end_mode: str,
) -> None:
    import threading

    from test_run_input_boundary import mouse_with_fake_pipe

    from zzz_od.application.battle_assistant.auto_battle import auto_battle_app
    from zzz_od.application.battle_assistant.auto_battle.auto_battle_app import (
        AutoBattleApp,
    )
    from zzz_od.auto_battle.managed_run_trace import ManagedRunTrace

    ctx, op, _ = native_scope
    battle = ctx.auto_battle_context
    ctx.battle_assistant_config = SimpleNamespace(auto_battle_config='Scope', use_merged_file=False,
                                                  auto_ultimate_enabled=False)
    ctx.dispatch_event = lambda *args: None
    controller = ctx.controller
    controller._mac_virtual_hid_lock = threading.Lock()
    controller._mac_virtual_hid_mouse, writes = mouse_with_fake_pipe()
    controller._mac_virtual_hid_closed = False
    controller._mac_virtual_hid_pinned = False
    controller._managed_run_input = None
    closed: list[bool] = []
    if end_mode in ('deferred_shutdown', 'deferred_shutdown_failure'):
        controller.btn_controller = SimpleNamespace(reset=lambda: None)
        controller.screenshot_controller.cleanup = lambda: None
        controller._mac_virtual_hid_mouse.close = lambda: closed.append(True)
        if end_mode == 'deferred_shutdown_failure':
            def fail_shutdown():
                raise RuntimeError('fake deferred shutdown failure')
            controller._mac_virtual_hid_mouse.close = fail_shutdown
    if end_mode == 'no_helper':
        controller._mac_virtual_hid_mouse = None
    battle.agent_context.init_auto_op = lambda **kwargs: None
    battle.dodge_context.init_auto_op = lambda **kwargs: None
    battle.target_context.init_auto_op = lambda **kwargs: None
    battle.init_battle_context = lambda: None
    battle.start_context_async = lambda: None
    battle.stop_context = lambda: None
    battle.prepare_verified_selection('Scope', lambda context, merged: op)
    trace = tmp_path / 'trace.jsonl'
    trace.touch(mode=0o600)
    trace_write = ManagedRunTrace.write

    def checked_write(self, event, *args, **kwargs):
        if event == 'stop_complete':
            controller.end_run_input_publication(object())
            battle.input_admission.end_publication(object())
            with pytest.raises(RunInputRejected):
                controller._get_mac_virtual_hid_mouse().click()
            assert not battle.input_admission.can_start()
            captured = op._input_token
            generation = battle._stop_generation
            battle.stop_auto_battle()
            assert battle._stop_generation == generation
            starter = threading.Thread(target=battle.resume_auto_battle)
            starter.start()
            starter.join(2)
            assert not starter.is_alive()
            assert op._input_token is captured
            if end_mode in ('deferred_shutdown', 'deferred_shutdown_failure'):
                assert controller.cleanup_after_app_shutdown() is False
                assert not closed
        result = trace_write(self, event, *args, **kwargs)
        if event == 'stop_complete':
            from one_dragon.base.operation.guarded_trace_evidence import accepted
            first = json.loads(trace.read_text().splitlines()[0])
            identity = (trace.stat().st_dev, trace.stat().st_ino, 0)
            assert not accepted(trace, identity, os.getpid(), first['started_ns'] / 1e9, time.monotonic(), 3)
        return result

    monkeypatch.setattr(ManagedRunTrace, 'write', checked_write)
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    monkeypatch.setenv('OD_REMIELLE_GUARD_TRACE', str(trace))
    monkeypatch.setattr(auto_battle_app, 'capture_from_environment', lambda *args, **kwargs: None)
    app = object.__new__(AutoBattleApp)
    app._managed_start_request = guarded_request(tmp_path)
    app.ctx = ctx
    app._managed_requested = False
    app._managed_started = False
    app._managed_trace = None
    app.round_success = lambda status=None: SimpleNamespace(is_success=True, status=status)
    app.round_fail = lambda status=None: SimpleNamespace(is_success=False, status=status)
    result = app.load_op()
    try:
        assert result.is_success
        assert app._managed_started and op.is_running
        assert battle._managed_input_monitor[0] is op._input_token
        assert battle._managed_input_monitor[1].ready.result(timeout=1)
        assert app._managed_start_request.test_peer.recv(1) == b'S'
        assert battle._managed_launch_enabled
        assert controller._managed_run_input == (battle.input_admission, op._input_token)
    finally:
        late_worker = battle.input_admission.acquire_lifetime(op._input_token)
        assert late_worker is not None
        if end_mode == 'cleanup_failure':
            def fail_cleanup() -> None:
                raise RuntimeError('fake cleanup failure')
            battle.stop_context = fail_cleanup
        elif end_mode == 'helper_replaced':
            controller._mac_virtual_hid_mouse, _ = mouse_with_fake_pipe()
        elif end_mode == 'controller_replaced':
            ctx.controller = object()
        elif end_mode == 'helper_retired':
            controller._mac_virtual_hid_mouse._pipe_retired = True
        elif end_mode == 'retirement_gate_failure':
            monkeypatch.setattr(controller, 'release_run_input_retirement', lambda *args: False)
        elif end_mode == 'admission_retirement_failure':
            monkeypatch.setattr(battle.input_admission, 'end_retirement', lambda *args: False)
        elif end_mode in ('controller_handoff_error', 'admission_handoff_error'):
            target = controller if end_mode == 'controller_handoff_error' else battle.input_admission
            name = 'end_run_input_publication' if end_mode == 'controller_handoff_error' else 'end_publication'
            original = getattr(target, name)

            def fail_owner(capability):
                active = (getattr(controller, '_publication_gate', None) if target is controller
                          else battle.input_admission._publishing[0])
                if capability is active:
                    raise RuntimeError('fake handoff failure')
                return original(capability)

            # The write-boundary test also probes an unrelated capability.
            # Patch after that probe instead of changing its contract.
            monkeypatch.setattr(target, name, fail_owner)
        if end_mode == 'trace_close_failure':
            original_close = ManagedRunTrace.close
            def fail_close(self):
                original_close(self)
                raise OSError('fake trace close failure')
            monkeypatch.setattr(ManagedRunTrace, 'close', fail_close)
        battle.stop_auto_battle()
        if end_mode in ('cleanup_failure', 'controller_replaced'):
            with pytest.raises((RuntimeError, RunInputRejected)):
                battle._managed_cleanup_future.result(timeout=3)
        else:
            battle._managed_cleanup_future.result(timeout=3)
        assert not battle._managed_drain_future.done()
        assert not battle.input_admission.can_start()
        assert controller._managed_run_input is not None
        battle.stop_auto_battle()
        assert not battle._managed_drain_future.done()
        with pytest.raises(RunInputRejected):
            controller._get_mac_virtual_hid_mouse().click()
        late_worker.release()
        success = end_mode in ('success', 'no_helper', 'deferred_shutdown')
        assert battle._managed_drain_future.result(timeout=3) is success
        records = [json.loads(line) for line in trace.read_text().splitlines()]
        committed = success or end_mode in ('controller_handoff_error', 'admission_handoff_error',
                                            'trace_close_failure', 'deferred_shutdown_failure')
        terminal = 'stop_complete' if committed else 'stop_incomplete'
        assert [record['event'] for record in records] == ['start', 'stop_issued', terminal]
        assert records[1]['stop_id'] == records[2]['stop_id']
        from one_dragon.base.operation.guarded_trace_evidence import accepted
        identity = (*((trace.stat().st_dev, trace.stat().st_ino)), 0)
        assert accepted(trace, identity, os.getpid(), records[0]['started_ns'] / 1e9,
                        time.monotonic(), 3) is success
        assert trace.with_name(trace.name + '.finalized').exists() is success
        if success:
            assert records[2]['physical_neutral'] == 'unverified'
            assert controller._managed_run_input is None
            if end_mode == 'success':
                with bind_run_input(battle.input_admission, op._input_token):
                    with pytest.raises(RunInputRejected):
                        controller._get_mac_virtual_hid_mouse().release()
                    with pytest.raises(RunInputRejected):
                        controller._get_mac_virtual_hid_mouse().key_up(4)
                controller._get_mac_virtual_hid_mouse().click()
                assert writes == ['click 1 100\n']
            elif end_mode == 'no_helper':
                assert controller._mac_virtual_hid_mouse is None
            else:
                assert closed == [True]
                assert battle._managed_handoff_failure == 'controller_shutdown'
                assert not battle.input_admission.can_start()
        else:
            assert not battle.input_admission.can_start()
            with pytest.raises(RunInputRejected):
                controller._get_mac_virtual_hid_mouse().click()
            if end_mode in ('controller_handoff_error', 'admission_handoff_error'):
                assert battle._managed_handoff_failure == end_mode.replace('_error', '_failed')
        if app._managed_trace is not None:
            app._managed_trace.close()
        app._managed_start_request.test_peer.close()


def test_real_app_refuses_opt_in_without_verified_selection(native_scope, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from zzz_od.application.battle_assistant.auto_battle.auto_battle_app import (
        AutoBattleApp,
    )

    ctx, op, _ = native_scope
    ctx.battle_assistant_config = SimpleNamespace(auto_battle_config='Scope', use_merged_file=False,
                                                  auto_ultimate_enabled=False)
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    app = object.__new__(AutoBattleApp)
    app._managed_start_request = guarded_request(tmp_path)
    app.ctx = ctx
    app._managed_requested = False
    app._managed_started = False
    app._managed_trace = None
    app.round_fail = lambda status=None: SimpleNamespace(is_success=False, status=status)
    result = app.load_op()
    assert not result.is_success and 'verified selection' in result.status
    assert not op.is_running


def test_pause_during_managed_start_requests_stop() -> None:
    from zzz_od.application.battle_assistant.auto_battle.auto_battle_app import (
        AutoBattleApp,
    )

    stopped: list[bool] = []
    app = object.__new__(AutoBattleApp)
    app.ctx = SimpleNamespace(auto_battle_context=SimpleNamespace(stop_auto_battle=lambda: stopped.append(True)))
    app._managed_requested = True
    app._managed_started = False
    app._managed_starting = True
    app._end_chain_capture = lambda reason: None
    app.handle_pause()
    assert stopped == [True]


def test_context_refuses_controller_replacement_during_publication() -> None:
    from threading import Lock

    from test_run_input_managed_launch import make_controller

    from zzz_od.context.zzz_context import ZContext

    controller, _ = make_controller()
    controller._publication_gate = object()
    ctx = object.__new__(ZContext)
    ctx._controller_lock = Lock()
    ctx.controller = controller
    replacement = object()
    with pytest.raises(RuntimeError, match='blocked during input publication'):
        ctx.controller = replacement
    assert ctx.controller is controller
    controller._publication_gate = None
    ctx.controller = replacement
    assert ctx.controller is replacement


def test_stop_during_start_trace_keeps_order_and_retires(
    native_scope, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from test_run_input_boundary import mouse_with_fake_pipe

    from zzz_od.application.battle_assistant.auto_battle.auto_battle_app import (
        AutoBattleApp,
    )
    from zzz_od.auto_battle.managed_run_trace import ManagedRunTrace

    ctx, op, _ = native_scope
    battle = ctx.auto_battle_context
    ctx.battle_assistant_config = SimpleNamespace(auto_battle_config='Scope', use_merged_file=False,
                                                  auto_ultimate_enabled=False)
    ctx.dispatch_event = lambda *args: None
    controller = ctx.controller
    controller._mac_virtual_hid_lock = threading.Lock()
    controller._mac_virtual_hid_mouse, _ = mouse_with_fake_pipe()
    controller._mac_virtual_hid_closed = False
    controller._mac_virtual_hid_pinned = False
    controller._managed_run_input = None
    battle.agent_context.init_auto_op = lambda **kwargs: None
    battle.dodge_context.init_auto_op = lambda **kwargs: None
    battle.target_context.init_auto_op = lambda **kwargs: None
    battle.init_battle_context = lambda: None
    battle.start_context_async = lambda: None
    battle.stop_context = lambda: None
    battle.prepare_verified_selection('Scope', lambda context, merged: op)
    trace = tmp_path / 'trace.jsonl'
    trace.touch(mode=0o600)
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    monkeypatch.setenv('OD_REMIELLE_GUARD_TRACE', str(trace))
    entered, proceed = threading.Event(), threading.Event()
    original = ManagedRunTrace.write

    def delayed_write(self, event, *args, **kwargs):
        if event == 'start':
            entered.set()
            assert proceed.wait(3)
        return original(self, event, *args, **kwargs)

    monkeypatch.setattr(ManagedRunTrace, 'write', delayed_write)
    app = object.__new__(AutoBattleApp)
    app.ctx = ctx
    app._managed_requested = app._managed_started = app._managed_starting = False
    app._managed_start_request = guarded_request(tmp_path)
    app._managed_trace = None
    app._end_chain_capture = lambda reason: None
    app.round_success = lambda status=None: SimpleNamespace(is_success=True, status=status)
    app.round_fail = lambda status=None: SimpleNamespace(is_success=False, status=status)
    results = []
    thread = threading.Thread(target=lambda: results.append(app.load_op()))
    thread.start()
    try:
        assert entered.wait(2)
        app.handle_pause()
        battle._managed_cleanup_future.result(timeout=3)
        assert not battle._managed_drain_future.done()
        assert not battle.input_admission.can_start()
    finally:
        proceed.set()
        thread.join(3)
    assert not thread.is_alive()
    assert not results[0].is_success
    assert battle._managed_drain_future.result(timeout=3)
    assert [json.loads(line)['event'] for line in trace.read_text().splitlines()] == [
        'start', 'stop_issued', 'stop_complete',
    ]
