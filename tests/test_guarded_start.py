import fcntl
import os
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from guarded_peer_fixture import acknowledge_fixture_peer
from test_run_input_managed_launch import prepare

from one_dragon.base.operation.application.application_run_context import ApplicationRunContext
from one_dragon.base.operation.guarded_start import GuardedStartPermit, GuardedStartRejected, GuardedStartRequest
from zzz_od.auto_battle.managed_run_trace import ManagedRunTrace

pytest_plugins = ('test_combo_observations',)


def permit(tmp_path: Path):
    directory = tmp_path / 'start'
    directory.mkdir(mode=0o700)
    owner = GuardedStartPermit.arm(directory, os.getpid(), time.monotonic_ns() + 5_000_000_000, 'a' * 32)
    return directory, owner


def install_test_channel(monkeypatch: pytest.MonkeyPatch):
    local, peer = socket.socketpair()
    monkeypatch.setenv('OD_REMIELLE_CHANNEL_FD', str(local.detach()))
    return peer


def test_revocation_is_independent_of_claim_file_lock(tmp_path: Path) -> None:
    directory, owner = permit(tmp_path)
    claim = GuardedStartPermit.claim(directory, os.getpid())
    fd = os.open(directory / 'claimed', os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert owner.revoke() == 'revoked'
        with pytest.raises(GuardedStartRejected): claim.commit()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_revoke_commit_are_one_atomic_decision(tmp_path: Path) -> None:
    for index in range(40):
        root = tmp_path / str(index); root.mkdir()
        directory, owner = permit(root)
        claim = GuardedStartPermit.claim(directory, os.getpid())
        barrier = threading.Barrier(2)
        outcomes = []
        def commit():
            barrier.wait()
            try:
                claim.commit()
                outcomes.append('committed')
            except GuardedStartRejected:
                outcomes.append('rejected')
        worker = threading.Thread(target=commit); worker.start()
        barrier.wait()
        decision = owner.revoke()
        worker.join(3)
        assert not worker.is_alive()
        assert (decision, outcomes) in [('revoked', ['rejected']), ('committed', ['committed'])]


def test_pid_expiry_duplicate_and_rearm_fail_closed(tmp_path: Path) -> None:
    directory, owner = permit(tmp_path)
    with pytest.raises(GuardedStartRejected): GuardedStartPermit.claim(directory, os.getpid() + 1)
    claim = GuardedStartPermit.claim(directory, os.getpid())
    with pytest.raises(GuardedStartRejected): GuardedStartPermit.claim(directory, os.getpid())
    owner.revoke()
    with pytest.raises(GuardedStartRejected): claim.commit()
    with pytest.raises(GuardedStartRejected): GuardedStartPermit.arm(directory, os.getpid(), time.monotonic_ns()+1_000_000_000)
    other = tmp_path/'expired'; other.mkdir(mode=0o700)
    GuardedStartPermit.arm(other, os.getpid(), time.monotonic_ns()+50_000_000)
    time.sleep(.06)
    with pytest.raises(GuardedStartRejected): GuardedStartPermit.claim(other, os.getpid())
    with pytest.raises(GuardedStartRejected): GuardedStartPermit.arm(tmp_path/'not-a-directory', os.getpid(), time.monotonic_ns()+9_000_000_000)


def test_idle_stop_cancels_queued_start_before_controller_init(tmp_path: Path) -> None:
    directory, owner = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    calls = []
    run = ApplicationRunContext(SimpleNamespace(controller=SimpleNamespace(init_before_context_run=lambda: calls.append('init'))))
    assert run.register_guarded_start(request)
    assert owner.revoke() == 'revoked'
    run.stop_running()
    assert not run.start_running(request) and not calls and run.is_context_stop
    run.finish_guarded_start(request)
    run._executor.shutdown(wait=True)


def test_stop_during_controller_init_prevents_running_commit(tmp_path: Path) -> None:
    directory, owner = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair(); request.channel.setblocking(False)
    entered, proceed = threading.Event(), threading.Event()
    def initialize():
        entered.set(); assert proceed.wait(3); return True
    run = ApplicationRunContext(SimpleNamespace(controller=SimpleNamespace(init_before_context_run=initialize)))
    assert run.register_guarded_start(request)
    result = []
    worker = threading.Thread(target=lambda: result.append(run.start_running(request))); worker.start()
    try:
        assert entered.wait(2)
        assert owner.revoke() == 'revoked'
        run.stop_running()
    finally:
        proceed.set(); worker.join(3)
        run._executor.shutdown(wait=True); request.channel.close(); peer.close()
    assert not worker.is_alive() and result == [False] and run.is_context_stop


def test_stop_before_managed_commit_cancels_exact_pending_launch(session, tmp_path: Path, monkeypatch) -> None:
    directory, owner = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, request.test_peer = socket.socketpair()
    request.channel.setblocking(False)
    request.channel_identity = (request.permit.pid, request.permit.session)
    controller, writes, op = prepare(session)
    battle = session.battle
    run = ApplicationRunContext(battle.ctx)
    battle.ctx.run_context = run
    assert run.register_guarded_start(request)
    trace_path = tmp_path/'trace'; trace_path.touch(mode=0o600)
    trace = ManagedRunTrace(trace_path)
    scope = SimpleNamespace(_managed_start_request=request, _managed_trace=trace, _managed_finished=False)
    battle._managed_scope_owner = scope; battle._managed_run_context = run; battle._managed_trace = trace
    acknowledge_fixture_peer(request, trace._path, getattr(request, 'test_peer', None) or peer)
    entered, proceed = threading.Event(), threading.Event()
    original = GuardedStartPermit.commit
    def delayed(self):
        entered.set(); assert proceed.wait(3); return original(self)
    monkeypatch.setattr(GuardedStartPermit, 'commit', delayed)
    errors = []
    def launch():
        try: battle.resume_auto_battle()
        except Exception as exc: errors.append(exc)
    worker = threading.Thread(target=launch); worker.start()
    try:
        assert entered.wait(2)
        assert owner.revoke() == 'revoked'
        run.stop_running()
    finally:
        proceed.set(); worker.join(3)
        run._executor.shutdown(wait=True)
        trace.close()
    assert not worker.is_alive() and len(errors) == 1 and isinstance(errors[0], GuardedStartRejected)
    assert not op.is_running and not writes and controller._managed_run_input is None


def test_idle_stop_after_atomic_commit_drains_exact_owner(session, tmp_path: Path) -> None:
    import json
    directory, owner = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, request.test_peer = socket.socketpair()
    request.channel.setblocking(False)
    request.channel_identity = (request.permit.pid, request.permit.session)
    controller, writes, op = prepare(session)
    battle = session.battle
    run = ApplicationRunContext(battle.ctx); battle.ctx.run_context = run
    assert run.register_guarded_start(request)
    trace_path = tmp_path/'trace'; trace_path.touch(mode=0o600)
    trace = ManagedRunTrace(trace_path)
    scope = SimpleNamespace(_managed_start_request=request, _managed_trace=trace, _managed_finished=False)
    battle._managed_scope_owner = scope; battle._managed_run_context = run; battle._managed_trace = trace
    acknowledge_fixture_peer(request, trace._path, getattr(request, 'test_peer', None) or peer)
    entered, proceed = threading.Event(), threading.Event()
    original = op.start_running_async
    leases = []
    def start(**kwargs):
        entered.set(); assert proceed.wait(3)
        result = original(**kwargs)
        if result: leases.append(battle.input_admission.acquire_lifetime(kwargs['managed_token']))
        return result
    op.start_running_async = start
    errors = []
    def launch():
        try: battle.resume_auto_battle()
        except Exception as exc: errors.append(exc)
    worker = threading.Thread(target=launch); worker.start()
    try:
        assert entered.wait(2)
        token = op._input_token
        assert owner.revoke() == 'committed'
        run.stop_running()
        run.stop_running()
    finally:
        proceed.set(); worker.join(3)
    assert not worker.is_alive() and not errors and not leases
    if hasattr(battle, '_managed_drain_future'):
        assert not battle._managed_drain_future.result(timeout=3)
    assert not battle.input_admission.is_open(token) and request.channel.fileno() == -1
    assert not op.is_running and not writes
    assert not trace_path.with_name('trace.finalized').exists()
    assert not trace_path.read_text()
    trace.close()
    run._executor.shutdown(wait=True)


def test_gui_queued_runner_is_cancelled_before_it_wakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon_qt.view.app_run_interface import AppRunInterface, AppRunner

    directory, owner = permit(tmp_path)
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    monkeypatch.setenv('OD_REMIELLE_START_DIRECTORY', str(directory))
    peer = install_test_channel(monkeypatch)
    calls = []
    ctx = SimpleNamespace(controller=SimpleNamespace(init_before_context_run=lambda: calls.append('init')),
                          current_instance_idx=0)
    ctx.run_context = ApplicationRunContext(ctx)
    ctx.run_context.run_application = lambda **kwargs: calls.append('application')
    runner = AppRunner(ctx)
    runner.start = lambda: calls.append('queued')
    view = SimpleNamespace(ctx=ctx, app_id='auto_battle', app_runner=runner,
                           guarded_target=lambda: ('a' * 32, lambda: None))
    AppRunInterface.run_app(view)
    assert calls == ['queued'] and runner.guarded_start is not None
    assert runner.guarded_start.channel_identity == (owner.pid, owner.session)
    assert owner.revoke() == 'revoked'
    ctx.run_context.stop_running()
    runner.run()
    assert calls == ['queued'] and runner.guarded_start is None
    ctx.run_context._executor.shutdown(wait=True)
    peer.close()


def test_revoke_before_initialization_reservation_has_no_side_effect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory, owner = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair(); request.channel.setblocking(False)
    entered, proceed = threading.Event(), threading.Event()
    original = GuardedStartPermit.begin_initialization
    calls = []
    def delayed(self):
        entered.set(); assert proceed.wait(3); original(self)
    monkeypatch.setattr(GuardedStartPermit, 'begin_initialization', delayed)
    run = ApplicationRunContext(SimpleNamespace(controller=SimpleNamespace(init_before_context_run=lambda: calls.append('init'))))
    assert run.register_guarded_start(request)
    result = []
    worker = threading.Thread(target=lambda: result.append(run.start_running(request)))
    worker.start()
    try:
        assert entered.wait(2)
        assert owner.revoke() == 'revoked'
        run.stop_running()
    finally:
        proceed.set(); worker.join(3); run._executor.shutdown(wait=True); request.channel.close(); peer.close()
    assert not worker.is_alive() and result == [False] and not calls


@pytest.mark.parametrize('revoke_fails', [False, True])
def test_f10_between_claim_and_registration_refuses_queued_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revoke_fails: bool,
) -> None:
    from one_dragon.base.operation.one_dragon_context import OneDragonContext
    from one_dragon_qt.view.app_run_interface import AppRunInterface, AppRunner

    directory, owner = permit(tmp_path)
    if revoke_fails:
        monkeypatch.setattr(GuardedStartPermit, 'revoke', lambda self: (_ for _ in ()).throw(OSError('injected')))
        with pytest.raises(OSError):
            owner.revoke()
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    monkeypatch.setenv('OD_REMIELLE_START_DIRECTORY', str(directory))
    peer = install_test_channel(monkeypatch)
    entered, proceed = threading.Event(), threading.Event()
    original = GuardedStartPermit.claim.__func__
    def blocked(cls, path, pid):
        result = original(cls, path, pid)
        entered.set(); assert proceed.wait(3)
        return result
    monkeypatch.setattr(GuardedStartPermit, 'claim', classmethod(blocked))
    ctx = SimpleNamespace(controller=SimpleNamespace(init_before_context_run=lambda: True), current_instance_idx=0)
    ctx.run_context = ApplicationRunContext(ctx)
    runner = AppRunner(ctx); submitted = []
    runner.start = lambda: submitted.append(True)
    view = SimpleNamespace(ctx=ctx, app_id='auto_battle', app_runner=runner,
                           guarded_target=lambda: ('a' * 32, lambda: None))
    keys = SimpleNamespace(key_start_running='f9', key_stop_running='f10', key_screenshot='f11',
                           run_context=ctx.run_context, dispatch_event=lambda *args: None)
    worker = threading.Thread(target=AppRunInterface.run_app, args=(view,)); worker.start()
    try:
        assert entered.wait(2)
        OneDragonContext._on_key_press(keys, 'f10')
    finally:
        proceed.set(); worker.join(3); ctx.run_context._executor.shutdown(wait=True)
    assert not worker.is_alive() and not submitted and runner.guarded_start is None
    if not revoke_fails:
        assert owner.revoke() == 'revoked'
    peer.close()


def test_f10_before_claim_invalidates_arm_even_if_revoke_fails_and_new_arm_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from one_dragon.base.operation.one_dragon_context import OneDragonContext
    from one_dragon_qt.view.app_run_interface import AppRunInterface, AppRunner

    directory, owner = permit(tmp_path)
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    monkeypatch.setenv('OD_REMIELLE_START_DIRECTORY', str(directory))
    peer = install_test_channel(monkeypatch)
    ctx = SimpleNamespace(controller=SimpleNamespace(init_before_context_run=lambda: True), current_instance_idx=0)
    ctx.run_context = ApplicationRunContext(ctx)
    runner = AppRunner(ctx); submitted = []
    runner.start = lambda: submitted.append(True)
    view = SimpleNamespace(ctx=ctx, app_id='auto_battle', app_runner=runner,
                           guarded_target=lambda: ('a' * 32, lambda: None))
    keys = SimpleNamespace(key_start_running='f9', key_stop_running='f10', key_screenshot='f11',
                           run_context=ctx.run_context, dispatch_event=lambda *args: None)
    monkeypatch.setattr(GuardedStartPermit, 'revoke', lambda self: (_ for _ in ()).throw(OSError('injected')))
    with pytest.raises(OSError): owner.revoke()
    OneDragonContext._on_key_press(keys, 'f10')
    AppRunInterface.run_app(view)
    assert not submitted and runner.guarded_start is None
    fresh = tmp_path / 'fresh'; fresh.mkdir(mode=0o700)
    GuardedStartPermit.arm(fresh, os.getpid(), time.monotonic_ns() + 5_000_000_000, 'a' * 32)
    monkeypatch.setenv('OD_REMIELLE_START_DIRECTORY', str(fresh))
    fresh_peer = install_test_channel(monkeypatch)
    AppRunInterface.run_app(view)
    assert submitted == [True] and runner.guarded_start is not None
    ctx.run_context.finish_guarded_start(runner.guarded_start)
    runner.guarded_start.channel.close()
    ctx.run_context._executor.shutdown(wait=True)
    peer.close(); fresh_peer.close()


def test_old_completion_cannot_clear_new_arm(tmp_path: Path) -> None:
    directory, _ = permit(tmp_path)
    old = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    run = ApplicationRunContext(SimpleNamespace(controller=SimpleNamespace(init_before_context_run=lambda: True)))
    assert run.register_guarded_start(old)
    run.stop_running(); run.finish_guarded_start(old)
    next_dir = tmp_path / 'next'; next_dir.mkdir(mode=0o700)
    GuardedStartPermit.arm(next_dir, os.getpid(), time.monotonic_ns() + 5_000_000_000, 'a' * 32)
    new = GuardedStartRequest(GuardedStartPermit.claim(next_dir, os.getpid()))
    assert run.register_guarded_start(new)
    run.finish_guarded_start(old)
    assert run._guarded_start_pending is new
    run.stop_running()
    assert new.cancelled
    run.finish_guarded_start(new); run._executor.shutdown(wait=True)


def test_unguarded_gui_start_keeps_existing_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon_qt.view.app_run_interface import AppRunInterface, AppRunner
    monkeypatch.delenv('OD_REMIELLE_GUARDED_RUN', raising=False)
    ctx = SimpleNamespace(controller=SimpleNamespace(init_before_context_run=lambda: True), current_instance_idx=0)
    ctx.run_context = ApplicationRunContext(ctx)
    runner = AppRunner(ctx); submitted = []
    runner.start = lambda: submitted.append(True)
    AppRunInterface.run_app(SimpleNamespace(ctx=ctx, app_id='auto_battle', app_runner=runner))
    assert submitted == [True] and runner.guarded_start is None
    ctx.run_context._executor.shutdown(wait=True)


def test_managed_launch_monitor_closes_exact_owner_on_eof(session, tmp_path: Path) -> None:
    directory, _ = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair(); request.channel.setblocking(False)
    request.channel_identity = (request.permit.pid, request.permit.session)
    controller, writes, op = prepare(session)
    battle = session.battle
    run = ApplicationRunContext(battle.ctx); battle.ctx.run_context = run
    assert run.register_guarded_start(request)
    path = tmp_path/'trace'; path.touch(mode=0o600)
    trace = ManagedRunTrace(path)
    scope = SimpleNamespace(_managed_start_request=request, _managed_trace=trace, _managed_finished=False)
    battle._managed_scope_owner = scope; battle._managed_run_context = run; battle._managed_trace = trace
    acknowledge_fixture_peer(request, trace._path, getattr(request, 'test_peer', None) or peer)
    try:
        battle.resume_auto_battle()
        token = op._input_token
        assert op.is_running and peer.recv(1) == b'S'
        binding = battle._managed_input_monitor
        assert binding[0] is token and binding[1].ready.result(timeout=2)
        peer.close()
        assert binding[1].done.result(timeout=3)
        battle._managed_cleanup_future.result(timeout=3)
        assert battle._managed_drain_future.result(timeout=3)
        assert not op.is_running and not writes and not battle.input_admission.is_open(token)
        assert request.channel.fileno() == -1
    finally:
        peer.close(); run._executor.shutdown(wait=True)
        if request.channel.fileno() >= 0: request.channel.close()
        if trace._fd >= 0: trace.close()


def test_eof_after_start_send_before_commit_invalidates_pending(session, tmp_path: Path, monkeypatch) -> None:
    directory, _ = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair(); request.channel.setblocking(False)
    request.channel_identity = (request.permit.pid, request.permit.session)
    controller, writes, op = prepare(session)
    battle = session.battle
    run = ApplicationRunContext(battle.ctx); battle.ctx.run_context = run
    assert run.register_guarded_start(request)
    path = tmp_path/'trace'; path.touch(mode=0o600); trace = ManagedRunTrace(path)
    scope = SimpleNamespace(_managed_start_request=request, _managed_trace=trace, _managed_finished=False)
    battle._managed_scope_owner = scope; battle._managed_run_context = run; battle._managed_trace = trace
    acknowledge_fixture_peer(request, trace._path, getattr(request, 'test_peer', None) or peer)
    entered, proceed = threading.Event(), threading.Event()
    original = GuardedStartPermit.commit
    def delayed(self):
        entered.set(); assert proceed.wait(3); original(self)
    monkeypatch.setattr(GuardedStartPermit, 'commit', delayed)
    errors = []
    def launch():
        try: battle.resume_auto_battle()
        except Exception as exc: errors.append(exc)
    worker = threading.Thread(target=launch); worker.start()
    try:
        assert entered.wait(2) and peer.recv(1) == b'S'
        peer.close()
        deadline = time.monotonic() + 2
        while battle._pending_managed_launch is not None and time.monotonic() < deadline: time.sleep(.005)
        assert battle._pending_managed_launch is None
    finally:
        proceed.set(); worker.join(3); peer.close(); run._executor.shutdown(wait=True); trace.close()
    assert not worker.is_alive() and not errors and not op.is_running and not writes
    assert controller._managed_run_input is None and request.channel.fileno() == -1


@pytest.mark.parametrize('identity', ['missing-channel', 'wrong-session', 'wrong-pid'])
def test_guarded_launch_rejects_missing_or_mismatched_channel(session, tmp_path: Path, identity: str) -> None:
    directory, _ = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    peer = None
    if identity != 'missing-channel':
        request.channel, peer = socket.socketpair(); request.channel.setblocking(False)
        request.channel_identity = ((request.permit.pid + 1, request.permit.session) if identity == 'wrong-pid'
                                    else (request.permit.pid, 'wrong'))
    controller, writes, op = prepare(session)
    battle = session.battle; run = ApplicationRunContext(battle.ctx); battle.ctx.run_context = run
    path = tmp_path/'trace'; path.touch(mode=0o600); trace = ManagedRunTrace(path)
    scope = SimpleNamespace(_managed_start_request=request, _managed_trace=trace, _managed_finished=False)
    battle._managed_scope_owner = scope; battle._managed_run_context = run; battle._managed_trace = trace
    acknowledge_fixture_peer(request, trace._path, getattr(request, 'test_peer', None) or peer)
    try:
        with pytest.raises(Exception, match='channel is unavailable'): battle.resume_auto_battle()
        assert not op.is_running and not writes and controller._managed_run_input is None
    finally:
        if peer is not None: peer.close()
        run._executor.shutdown(wait=True); trace.close()


def test_closed_peer_before_managed_launch_cannot_start(session, tmp_path: Path) -> None:
    directory, _ = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair(); request.channel.setblocking(False)
    request.channel_identity = (request.permit.pid, request.permit.session)
    peer.close()
    controller, writes, op = prepare(session)
    battle = session.battle; run = ApplicationRunContext(battle.ctx); battle.ctx.run_context = run
    path = tmp_path/'trace'; path.touch(mode=0o600); trace = ManagedRunTrace(path)
    scope = SimpleNamespace(_managed_start_request=request, _managed_trace=trace, _managed_finished=False)
    battle._managed_scope_owner = scope; battle._managed_run_context = run; battle._managed_trace = trace
    acknowledge_fixture_peer(request, trace._path, getattr(request, 'test_peer', None) or peer)
    try:
        with pytest.raises((OSError, RuntimeError)): battle.resume_auto_battle()
        assert not op.is_running and not writes and controller._managed_run_input is None
        assert request.channel.fileno() == -1
    finally:
        run._executor.shutdown(wait=True); trace.close()


def test_eof_releases_admitted_hold_once_during_managed_cleanup(session, tmp_path: Path) -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_input
    directory, _ = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair(); request.channel.setblocking(False)
    request.channel_identity = (request.permit.pid, request.permit.session)
    controller, writes, op = prepare(session)
    battle = session.battle; run = ApplicationRunContext(battle.ctx); battle.ctx.run_context = run
    path = tmp_path/'trace'; path.touch(mode=0o600); trace = ManagedRunTrace(path)
    scope = SimpleNamespace(_managed_start_request=request, _managed_trace=trace, _managed_finished=False)
    battle._managed_scope_owner = scope; battle._managed_run_context = run; battle._managed_trace = trace
    acknowledge_fixture_peer(request, trace._path, getattr(request, 'test_peer', None) or peer)
    try:
        battle.resume_auto_battle(); token = op._input_token
        assert peer.recv(1) == b'S'
        mouse = controller._get_mac_virtual_hid_mouse()
        with bind_run_input(battle.input_admission, token): mouse.press()
        assert peer.recv(1) == b'C'
        assert peer.recv(1) == b'I'
        battle.stop_context = lambda: mouse.release()
        monitor = battle._managed_input_monitor[1]
        peer.close(); assert monitor.done.result(timeout=3)
        battle._managed_cleanup_future.result(timeout=3)
        assert battle._managed_drain_future.result(timeout=3)
        assert writes == ['press 1 0\n', 'release 1 0\n']
    finally:
        peer.close(); run._executor.shutdown(wait=True)
        if request.channel.fileno() >= 0: request.channel.close()
        if trace._fd >= 0: trace.close()
