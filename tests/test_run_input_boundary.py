from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace

import pytest

from one_dragon.base.controller.macos_vhid import MacVirtualHIDMouse
from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputRejected,
    bind_run_input,
)


def mouse_with_fake_pipe() -> tuple[MacVirtualHIDMouse, list[str]]:
    writes: list[str] = []
    mouse = object.__new__(MacVirtualHIDMouse)
    mouse._pipe_retired = False
    mouse._lock = Lock()
    mouse._process = SimpleNamespace(
        poll=lambda: None,
        stdin=SimpleNamespace(write=lambda line: writes.append(line) or len(line), flush=lambda: None, close=lambda: None),
    )
    mouse._read_line = lambda timeout: 'OK'
    return mouse, writes


@pytest.mark.parametrize('action', ['click', 'press', 'move', 'key'])
def test_closed_run_cannot_start_a_bound_native_command(action: str) -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    commands = {
        'click': lambda: mouse.click(),
        'press': lambda: mouse.press(),
        'move': lambda: mouse.move_relative(1, 0),
        'key': lambda: mouse.key_down(4),
    }
    cleanup = owner.close(token)
    assert cleanup is not None
    with bind_run_input(owner, token), pytest.raises(RunInputRejected):
        commands[action]()
    assert not writes
    cleanup.finish()
    assert not owner.failed(token)


def test_native_reservation_remains_owned_through_ack() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    entered, proceed = Event(), Event()

    def reply(timeout: float) -> str:
        entered.set()
        assert proceed.wait(3)
        return 'OK'

    mouse._read_line = reply

    def send() -> None:
        with bind_run_input(owner, token):
            mouse.click()

    worker = Thread(target=send)
    worker.start()
    try:
        assert entered.wait(2)
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
        assert owner.start() is None
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert writes == ['click 1 100\n']
    assert owner.start() is not None


def test_unbound_nonbattle_command_is_unchanged() -> None:
    mouse, writes = mouse_with_fake_pipe()
    mouse.key_down(4)
    assert writes == ['key down 4\n']


def test_executor_carries_original_run_to_native_write() -> None:
    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    entered, proceed = Event(), Event()

    class QueuedKey(AtomicOp):
        def execute(self) -> None:
            entered.set()
            assert proceed.wait(3)
            mouse.key_down(4)

    run = OperationExecutor([QueuedKey('key')], 0, owner, token)
    future = run.run_async()
    try:
        assert entered.wait(2)
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
        assert owner.start() is None
    finally:
        proceed.set()
    assert future.result(timeout=3) is False
    assert not writes
    assert not owner.failed(token)


def test_closed_bound_run_does_not_move_mac_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.controller import pc_controller_base

    owner = RunInputAdmission()
    token = owner.start()
    moves: list[tuple[int, int]] = []
    monkeypatch.setattr(pc_controller_base.sys, 'platform', 'darwin')
    monkeypatch.setattr(pc_controller_base.pyautogui, 'moveTo', lambda x, y: moves.append((x, y)))
    cleanup = owner.close(token)
    assert cleanup is not None
    with bind_run_input(owner, token), pytest.raises(RunInputRejected):
        pc_controller_base._move_cursor(10, 20)
    assert not moves
    cleanup.finish()


def test_failed_native_ack_retains_run_failure() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse._read_line = lambda timeout: 'ERROR rejected'
    with bind_run_input(owner, token), pytest.raises(RuntimeError, match='rejected'):
        mouse.key_down(4)
    assert writes == ['key down 4\n']
    assert owner.failed(token)
    assert owner.native_outcomes(token) == frozenset({'failed'})
    cleanup = owner.close(token)
    assert cleanup is not None
    cleanup.finish()
    assert owner.start() is None


def test_queued_chain_detector_keeps_its_old_run_identity() -> None:
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

    owner = RunInputAdmission()
    old = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    operator = SimpleNamespace(_input_token=old)
    fake = SimpleNamespace(
        _stopping=False, _stop_generation=1, auto_op=operator,
        state_record_service=SimpleNamespace(started_at=100.0),
        input_admission=owner,
        check_chain_attack=lambda screen, at: mouse.key_down(4),
    )
    cleanup = owner.close(old)
    assert cleanup is not None
    cleanup.finish()
    new = owner.start()
    assert new is not None and new is not old
    operator._input_token = new
    fake._stop_generation = 2
    fake.state_record_service.started_at = 200.0
    AutoBattleContext._check_chain_for_run(fake, None, 101.0, 1, 100.0, operator, old)
    assert not writes


def test_chain_detector_cannot_write_after_stop_during_recognition() -> None:
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    entered, proceed = Event(), Event()
    errors: list[BaseException] = []
    operator = SimpleNamespace(_input_token=token)

    def check(screen: object, at: float) -> None:
        entered.set()
        assert proceed.wait(3)
        mouse.key_down(4)

    fake = SimpleNamespace(
        _stopping=False, _stop_generation=1, auto_op=operator,
        state_record_service=SimpleNamespace(started_at=100.0),
        input_admission=owner, check_chain_attack=check,
    )

    def run() -> None:
        try:
            AutoBattleContext._check_chain_for_run(fake, None, 101.0, 1, 100.0, operator, token)
        except BaseException as error:
            errors.append(error)

    worker = Thread(target=run)
    worker.start()
    try:
        assert entered.wait(2)
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RunInputRejected)
    assert not writes


@pytest.mark.parametrize('action', ['click', 'key'])
def test_waiting_for_hid_lock_is_rechecked_after_stop(action: str) -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    entered = Event()
    errors: list[BaseException] = []

    def send() -> None:
        try:
            with bind_run_input(owner, token):
                entered.set()
                mouse.click() if action == 'click' else mouse.key_down(4)
        except BaseException as error:
            errors.append(error)

    with mouse._lock:
        worker = Thread(target=send)
        worker.start()
        assert entered.wait(2)
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
    worker.join(3)
    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RunInputRejected)
    assert not writes


def test_timed_out_native_ack_blocks_next_run() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()

    def timeout(_: float) -> str:
        raise TimeoutError('unconfirmed')

    mouse._read_line = timeout
    with bind_run_input(owner, token), pytest.raises(TimeoutError):
        mouse.click()
    assert writes == ['click 1 100\n']
    cleanup = owner.close(token)
    assert cleanup is not None
    cleanup.finish()
    assert owner.failed(token)
    assert owner.native_outcomes(token) == frozenset({'unknown'})
    assert owner.start() is None


def test_unavailable_bound_helper_blocks_next_run() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse._process.poll = lambda: 1
    with bind_run_input(owner, token), pytest.raises(RuntimeError):
        mouse.key_down(4)
    assert not writes
    cleanup = owner.close(token)
    assert cleanup is not None
    cleanup.finish()
    assert owner.failed(token)
    assert owner.start() is None


def test_late_old_device_failure_does_not_poison_new_run() -> None:
    owner = RunInputAdmission()
    old = owner.start()
    cleanup = owner.close(old)
    assert cleanup is not None
    cleanup.finish()
    new = owner.start()
    assert new is not None and new is not old
    owner.record_device_uncertain(old)
    assert not owner.failed(new)
    next_cleanup = owner.close(new)
    assert next_cleanup is not None
    next_cleanup.finish()
    assert owner.start() is not None


def test_enrolled_helper_accepts_only_owning_cleanup_once() -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_cleanup

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)
    assert cleanup is not None
    with pytest.raises(RunInputRejected):
        mouse.release()
    with bind_run_cleanup(cleanup):
        with pytest.raises(RunInputRejected):
            mouse.click()
        mouse.release()
        with pytest.raises(RunInputRejected):
            mouse.release()
    cleanup.finish()
    assert writes == ['press 1 0\n', 'release 1 0\n']
    mouse.retire_run_input(owner, token)
    assert owner.start() is not None


def test_cleanup_cannot_release_a_different_helper_epoch() -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_cleanup

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    other, other_writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    other.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)
    assert cleanup is not None
    with bind_run_cleanup(cleanup):
        with pytest.raises(RunInputRejected):
            other.release()
        mouse.release()
    cleanup.finish()
    assert writes == ['press 1 0\n', 'release 1 0\n']
    assert not other_writes


@pytest.mark.parametrize('kind', ['key', 'modifier'])
def test_enrolled_key_release_requires_owned_cleanup(kind: str) -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_cleanup

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.key_down(4) if kind == 'key' else mouse.modifier_down(2)
    cleanup = owner.close(token)
    assert cleanup is not None
    with bind_run_cleanup(cleanup):
        mouse.key_up(4) if kind == 'key' else mouse.modifier_up(2)
    cleanup.finish()
    expected = ['key down 4\n', 'key up 4\n'] if kind == 'key' else ['mod down 2\n', 'mod up 2\n']
    assert writes == expected
    mouse.retire_run_input(owner, token)
    assert owner.start() is not None


def test_failed_owned_release_quarantines_the_device() -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_cleanup

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)
    assert cleanup is not None
    mouse._read_line = lambda timeout: 'ERROR rejected'
    with bind_run_cleanup(cleanup), pytest.raises(RuntimeError, match='rejected'):
        mouse.release()
    cleanup.finish()
    assert writes == ['press 1 0\n', 'release 1 0\n']
    assert owner.failed(token)
    assert owner.start() is None


def test_late_press_ack_after_cleanup_never_allows_restart() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    entered, proceed = Event(), Event()

    def reply(timeout: float) -> str:
        entered.set()
        assert proceed.wait(3)
        return 'OK'

    mouse._read_line = reply

    def send() -> None:
        with bind_run_input(owner, token):
            mouse.press()

    worker = Thread(target=send)
    worker.start()
    try:
        assert entered.wait(2)
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
        assert owner.start() is None
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert writes == ['press 1 0\n']
    assert owner.start() is None


def test_enrolled_helper_rejects_a_different_owner() -> None:
    first = RunInputAdmission()
    second = RunInputAdmission()
    first_token = first.start()
    second_token = second.start()
    mouse, _ = mouse_with_fake_pipe()
    mouse.enroll_run_input(first, first_token)
    with pytest.raises(RunInputRejected):
        mouse.enroll_run_input(second, second_token)


def test_managed_helper_rejects_unbound_input() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with pytest.raises(RunInputRejected):
        mouse.click()
    assert not writes


def test_timer_hold_and_stop_cleanup_race_release_only_once() -> None:
    from one_dragon.base.operation.run_input_admission import (
        bind_run_cleanup,
        bind_run_hold,
    )

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    hold = mouse.capture_run_hold('mouse:1')
    assert hold is not None
    cleanup = owner.close(token)
    assert cleanup is not None
    barrier = Barrier(3)
    outcomes: list[str] = []

    def attempt(timer: bool) -> None:
        try:
            with bind_run_hold(hold) if timer else bind_run_cleanup(cleanup):
                barrier.wait()
                mouse.release()
            outcomes.append('released')
        except RunInputRejected:
            outcomes.append('rejected')

    workers = [Thread(target=attempt, args=(choice,)) for choice in (False, True)]
    for worker in workers:
        worker.start()
    barrier.wait()
    for worker in workers:
        worker.join(3)
        assert not worker.is_alive()
    cleanup.finish()
    assert sorted(outcomes) == ['rejected', 'released']
    assert writes == ['press 1 0\n', 'release 1 0\n']
    assert not owner.failed(token)
    mouse.retire_run_input(owner, token)
    assert owner.start() is not None


def test_old_hold_capability_cannot_release_a_later_hold() -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_hold

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    old = mouse.capture_run_hold('mouse:1')
    assert old is not None
    with bind_run_hold(old):
        mouse.release()
    with bind_run_input(owner, token):
        mouse.press()
    new = mouse.capture_run_hold('mouse:1')
    assert new is not None and new is not old
    with bind_run_hold(old), pytest.raises(RunInputRejected):
        mouse.release()
    with bind_run_hold(new):
        mouse.release()
    cleanup = owner.close(token)
    assert cleanup is not None
    cleanup.finish()
    assert writes == ['press 1 0\n', 'release 1 0\n', 'press 1 0\n', 'release 1 0\n']


def test_retired_helper_closure_is_not_a_release_acknowledgement(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_cleanup

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)
    assert cleanup is not None
    mouse._pipe_retired = True
    monkeypatch.setattr(mouse, '_finish_retired_locked', lambda: None)
    with bind_run_cleanup(cleanup), pytest.raises(RuntimeError, match='acknowledg'):
        mouse.release()
    cleanup.finish()
    assert writes == ['press 1 0\n']
    assert owner.failed(token)
    assert owner.start() is None


def test_enrolled_helper_requires_confirmed_retirement_before_next_run() -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_cleanup

    owner = RunInputAdmission()
    token = owner.start()
    mouse, _ = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)
    assert cleanup is not None
    with pytest.raises(RunInputRejected):
        mouse.retire_run_input(owner, token)
    with bind_run_cleanup(cleanup):
        mouse.release()
    cleanup.finish()
    assert owner.start() is None
    mouse.retire_run_input(owner, token)
    next_token = owner.start()
    assert next_token is not None
    mouse.enroll_run_input(owner, next_token)


def test_operator_stop_binds_only_its_owned_cleanup() -> None:
    from threading import RLock

    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    op = AutoBattleOperator.__new__(AutoBattleOperator)
    op._input_admission = owner
    op._input_token = token
    op._lifecycle_lock = RLock()
    op._pending_start = None
    op._periodic_generation = 1
    op._stop_event = Event()
    op._task_lock = Lock()
    op._run_stop = Event()
    op._pending_triggers = {}
    op.is_running = True
    op.state_record_service = SimpleNamespace(invalidate_pending_updates=lambda: None)
    op.running_executor = SimpleNamespace(stop=lambda: mouse.release(), stop_managed=lambda: mouse.release())
    op.running_executor_cnt = SimpleNamespace(set=lambda value: None)
    op._task_future = None
    op.stop_running()
    assert writes == ['press 1 0\n', 'release 1 0\n']
    assert not owner.failed(token)
    mouse.retire_run_input(owner, token)
    assert owner.start() is not None


def test_touch_timer_releases_its_captured_helper_after_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.controller import pc_controller_base
    from one_dragon.base.geometry.point import Point

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    controller = object.__new__(pc_controller_base.PcControllerBase)
    controller.game_win = SimpleNamespace(game2win_pos=lambda point: point, is_win_active=True)
    controller._touch_held = False
    controller._touch_float_pos = None
    controller._touch_sent_pos = None
    monkeypatch.setattr(controller, '_get_mac_virtual_hid_mouse', lambda: mouse)
    monkeypatch.setattr(controller, '_before_hid_input', lambda: None)
    monkeypatch.setattr(pc_controller_base.sys, 'platform', 'darwin')
    monkeypatch.setattr(pc_controller_base.pyautogui, 'moveTo', lambda x, y: None)
    monkeypatch.setattr(pc_controller_base.time, 'sleep', lambda _: None)
    with bind_run_input(owner, token):
        assert controller.touch_down(Point(10, 20))
    cleanup = owner.close(token)
    assert cleanup is not None
    controller.touch_up()
    cleanup.finish()
    assert writes[-2:] == ['press 1 0\n', 'release 1 0\n']
    mouse.retire_run_input(owner, token)
    assert owner.start() is not None


def test_queued_playcover_detector_cannot_use_a_later_run() -> None:
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

    owner = RunInputAdmission()
    old = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    operator = SimpleNamespace(_input_token=old)
    fake = SimpleNamespace(
        _stopping=False, _stop_generation=1, auto_op=operator,
        state_record_service=SimpleNamespace(started_at=100.0), input_admission=owner,
        _check_playcover_agent_and_assist=lambda screen, at, generation: mouse.key_down(4),
    )
    cleanup = owner.close(old)
    assert cleanup is not None
    cleanup.finish()
    new = owner.start()
    assert new is not None
    operator._input_token = new
    fake._stop_generation = 2
    fake.state_record_service.started_at = 200.0
    AutoBattleContext._check_playcover_for_run(fake, None, 101.0, 1, 100.0, operator, old)
    assert not writes


def test_playcover_detector_rechecks_admission_after_recognition() -> None:
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    entered, proceed = Event(), Event()
    operator = SimpleNamespace(_input_token=token)

    def check(screen: object, at: float, generation: int) -> None:
        entered.set()
        assert proceed.wait(3)
        mouse.key_down(4)

    fake = SimpleNamespace(
        _stopping=False, _stop_generation=1, auto_op=operator,
        state_record_service=SimpleNamespace(started_at=100.0), input_admission=owner,
        _check_playcover_agent_and_assist=check,
    )
    worker = Thread(target=AutoBattleContext._check_playcover_for_run,
                    args=(fake, None, 101.0, 1, 100.0, operator, token))
    worker.start()
    try:
        assert entered.wait(2)
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert not writes
    assert not owner.failed(token)


def test_operator_and_context_share_one_owned_cleanup() -> None:
    from threading import RLock

    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
        mouse.key_down(4)
    op = AutoBattleOperator.__new__(AutoBattleOperator)
    op._input_admission = owner
    op._input_token = token
    op._lifecycle_lock = RLock()
    op._pending_start = None
    op._periodic_generation = 1
    op._stop_event = Event()
    op._task_lock = Lock()
    op._run_stop = Event()
    op._pending_triggers = {}
    op.is_running = True
    op.state_record_service = SimpleNamespace(invalidate_pending_updates=lambda: None)
    op.running_executor = SimpleNamespace(stop=lambda: mouse.release())
    op.running_executor_cnt = SimpleNamespace(set=lambda value: None)
    op._task_future = None
    op.stop_running_with_context(lambda: mouse.key_up(4))
    assert writes == ['press 1 0\n', 'key down 4\n', 'release 1 0\n', 'key up 4\n']
    assert not owner.failed(token)
    mouse.retire_run_input(owner, token)
    assert owner.start() is not None


def test_rejected_press_has_no_hold_and_stays_quarantined() -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_cleanup

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    responses = iter(['ERROR denied'])
    mouse._read_line = lambda timeout: next(responses)
    with bind_run_input(owner, token), pytest.raises(RuntimeError):
        mouse.press()
    cleanup = owner.close(token)
    assert cleanup is not None
    with bind_run_cleanup(cleanup), pytest.raises(RunInputRejected):
        mouse.release()
    cleanup.finish()
    assert writes == ['press 1 0\n']
    assert owner.failed(token)
    assert owner.start() is None


@pytest.mark.parametrize('direct_first', [True, False])
def test_managed_context_owns_direct_and_context_stop(direct_first: bool) -> None:
    from threading import RLock

    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
        mouse.key_down(4)
    battle = AutoBattleContext.__new__(AutoBattleContext)
    battle._lifecycle_lock = Lock()
    battle._stopping = False
    battle._stop_generation = 0
    battle._last_cleanup_token = None
    battle.input_admission = owner
    battle.stop_context = lambda: mouse.key_up(4)
    op = AutoBattleOperator.__new__(AutoBattleOperator)
    battle.auto_op = op
    op.ctx = battle
    op._input_admission = owner
    op._input_token = token
    op._managed_stop_token = token
    op._lifecycle_lock = RLock()
    op._pending_start = None
    op._periodic_generation = 1
    op._stop_event = Event()
    op._task_lock = Lock()
    op._run_stop = Event()
    op._pending_triggers = {}
    op.is_running = True
    op.state_record_service = SimpleNamespace(invalidate_pending_updates=lambda: None)
    op.running_executor = SimpleNamespace(stop=lambda: mouse.release(), stop_managed=lambda: mouse.release())
    op.running_executor_cnt = SimpleNamespace(set=lambda value: None)
    op._task_future = None
    if direct_first:
        op.stop_running()
        battle.stop_auto_battle()
    else:
        battle.stop_auto_battle()
        op.stop_running()
    battle._managed_cleanup_future.result(timeout=3)
    assert writes == ['press 1 0\n', 'key down 4\n', 'release 1 0\n', 'key up 4\n']
    assert not owner.failed(token)
    mouse.retire_run_input(owner, token)
    new = owner.start()
    assert new is not None
    op._input_token = new
    op.stop_running()
    assert len(writes) == 4


def test_managed_context_duplicate_stop_waits_for_existing_owner_without_waiting() -> None:
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

    owner = RunInputAdmission()
    token = owner.start()
    entered, proceed = Event(), Event()
    calls: list[str] = []
    battle = AutoBattleContext.__new__(AutoBattleContext)
    battle._lifecycle_lock = Lock()
    battle._stopping = False
    battle._stop_generation = 0
    battle._last_cleanup_token = None
    battle.input_admission = owner
    battle.stop_context = lambda: calls.append('context')

    def stop_owned(cleanup: object) -> None:
        calls.append('operator')
        entered.set()
        assert proceed.wait(3)

    operator = SimpleNamespace(_input_token=token, _managed_stop_token=token, _stop_managed_owned=stop_owned,
                               _stop_event=Event(), _run_stop=Event())
    battle.auto_op = operator
    worker = Thread(target=battle.stop_auto_battle)
    worker.start()
    try:
        assert entered.wait(2)
        battle.stop_auto_battle()
        battle._stop_managed_operator(operator, token)
        assert owner.start() is None
        assert calls == ['operator']
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    battle._managed_cleanup_future.result(timeout=3)
    battle.stop_auto_battle()
    assert calls == ['operator', 'context']
    assert owner.start() is not None


def test_managed_context_cleanup_failure_is_recorded_and_not_retried() -> None:
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

    owner = RunInputAdmission()
    token = owner.start()
    calls: list[str] = []
    battle = AutoBattleContext.__new__(AutoBattleContext)
    battle._lifecycle_lock = Lock()
    battle._stopping = False
    battle._stop_generation = 0
    battle._last_cleanup_token = None
    battle.input_admission = owner

    def fail() -> None:
        calls.append('context')
        raise RuntimeError('cleanup failed')

    battle.stop_context = fail
    operator = SimpleNamespace(
        _input_token=token, _managed_stop_token=token, _stop_event=Event(), _run_stop=Event(),
        _stop_managed_owned=lambda cleanup: calls.append('operator'),
    )
    battle.auto_op = operator
    battle.stop_auto_battle()
    with pytest.raises(RuntimeError, match='cleanup failed'):
        battle._managed_cleanup_future.result(timeout=3)
    battle.stop_auto_battle()
    assert calls == ['operator', 'context']
    assert owner.failed(token)


def test_unknown_press_retains_original_hold_but_retired_helper_is_not_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_hold

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    mouse._read_line = lambda timeout: (_ for _ in ()).throw(TimeoutError('missing reply'))
    monkeypatch.setattr(mouse, '_finish_retired_locked', lambda: None)
    with bind_run_input(owner, token), pytest.raises(TimeoutError):
        mouse.press()
    hold = mouse.capture_run_hold('mouse:1')
    assert hold is not None
    with bind_run_hold(hold), pytest.raises(RuntimeError, match='not acknowledged'):
        mouse.release()
    assert writes == ['press 1 0\n']
    assert owner.failed(token)


def test_timed_mouse_press_releases_original_hold_after_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.controller import pc_controller_base

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    controller = object.__new__(pc_controller_base.PcControllerBase)
    entered, proceed = Event(), Event()
    monkeypatch.setattr(controller, '_get_mac_virtual_hid_mouse', lambda: mouse)
    monkeypatch.setattr(controller, '_before_hid_input', lambda: None)
    monkeypatch.setattr(pc_controller_base.sys, 'platform', 'darwin')
    monkeypatch.setattr(pc_controller_base.pc_button_utils, 'is_mouse_button', lambda key: True)
    monkeypatch.setattr(pc_controller_base.pc_button_utils, 'get_mouse_button', lambda key: SimpleNamespace(name='left'))

    def wait(duration: float) -> None:
        entered.set()
        assert proceed.wait(3)

    monkeypatch.setattr(pc_controller_base.time, 'sleep', wait)

    def press() -> None:
        with bind_run_input(owner, token):
            controller.btn_press('mouse', press_time=1)

    worker = Thread(target=press)
    worker.start()
    try:
        assert entered.wait(2)
        cleanup = owner.close(token)
        assert cleanup is not None
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    cleanup.finish()
    assert writes == ['press 1 0\n', 'release 1 0\n']
    assert not owner.failed(token)


@pytest.mark.parametrize(('key', 'down', 'up'), [
    ('a', 'key down 4\n', 'key up 4\n'),
    ('shift', 'mod down 2\n', 'mod up 2\n'),
    ('mouse_left', 'press 1 0\n', 'release 1 0\n'),
])
def test_dispatch_cleanup_releases_only_its_original_helper(
    monkeypatch: pytest.MonkeyPatch, key: str, down: str, up: str,
) -> None:
    from one_dragon.base.controller import pc_controller_base
    from zzz_od.controller import zzz_pc_controller
    from zzz_od.controller.button_dispatch import ButtonDispatch

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    controller = object.__new__(zzz_pc_controller.ZPcController)
    controller._managed_run_input = (owner, token)
    controller._mac_virtual_hid_lock = Lock()
    controller._mac_virtual_hid_mouse = mouse
    controller._mac_virtual_hid_closed = False
    controller._mac_virtual_hid_pinned = False
    controller.game_win = SimpleNamespace(is_win_active=True)
    monkeypatch.setattr(controller, '_route_touch_key', lambda *args: False)
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(zzz_pc_controller, 'sys', SimpleNamespace(platform='darwin'))
    dispatch = ButtonDispatch()
    with bind_run_input(owner, token), dispatch.bind():
        controller.btn_press(key)
    assert dispatch.managed_hold is not None
    dispatch.cancelled.set()
    with dispatch.bind(cleanup=True):
        controller.btn_release(key)
    assert writes == [down, up]
    assert not owner.failed(token)


def test_stop_cleanup_releases_shared_joystick_without_intermediate_motion() -> None:
    from threading import RLock

    from one_dragon.base.geometry.point import Point
    from one_dragon.base.operation.run_input_admission import bind_run_cleanup
    from zzz_od.controller.zzz_pc_controller import ZPcController

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    hold = mouse.capture_run_hold('mouse:1')
    controller = object.__new__(ZPcController)
    controller._managed_run_input = (owner, token)
    controller._touch_lock = RLock()
    controller._touch_owner = 'move'
    controller._touch_move_actions = {'move_w', 'move_d'}
    controller._touch_move_tokens = {'move_w': object(), 'move_d': object()}
    controller._touch_vec = Point(1, 1)
    controller._touch_generation = 1
    controller._touch_held = True
    controller._touch_float_pos = (1.0, 1.0)
    controller._touch_sent_pos = Point(1, 1)
    controller._run_touch_hold = (mouse, hold)
    controller._traced_hold = None
    controller._touch_dispatch = None
    cleanup = owner.close(token)
    assert cleanup is not None
    with bind_run_cleanup(cleanup):
        controller._touch_move_action('move_w', 'release', None)
    cleanup.finish()
    assert writes == ['press 1 0\n', 'release 1 0\n']
    assert not controller._touch_move_actions
    assert not owner.failed(token)


def test_action_cleanup_does_not_move_joystick_owned_by_multiple_actions() -> None:
    from threading import RLock

    from zzz_od.controller.button_dispatch import ButtonDispatch
    from zzz_od.controller.zzz_pc_controller import ZPcController

    owner = RunInputAdmission()
    token = owner.start()
    controller = object.__new__(ZPcController)
    controller._managed_run_input = (owner, token)
    controller._touch_lock = RLock()
    controller._touch_owner = 'move'
    controller._touch_move_actions = {'move_w', 'move_d'}
    controller._touch_move_tokens = {'move_w': object(), 'move_d': object()}
    dispatch = ButtonDispatch()
    with pytest.raises(RunInputRejected), dispatch.bind(cleanup=True):
        controller._touch_move_action('move_w', 'release', None)
    assert controller._touch_move_actions == {'move_w', 'move_d'}


def test_action_cleanup_after_ack_before_dispatch_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.controller import pc_controller_base
    from zzz_od.controller import zzz_pc_controller
    from zzz_od.controller.button_dispatch import ButtonDispatch

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    controller = object.__new__(zzz_pc_controller.ZPcController)
    controller._managed_run_input = (owner, token)
    controller._mac_virtual_hid_lock = Lock()
    controller._mac_virtual_hid_mouse = mouse
    controller._mac_virtual_hid_closed = False
    controller._mac_virtual_hid_pinned = False
    controller.game_win = SimpleNamespace(is_win_active=True)
    monkeypatch.setattr(controller, '_route_touch_key', lambda *args: False)
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(zzz_pc_controller, 'sys', SimpleNamespace(platform='darwin'))
    original = pc_controller_base.PcControllerBase.btn_press
    entered, proceed = Event(), Event()

    def delayed(self: object, key: str, duration: float | None = None) -> None:
        original(self, key, duration)
        entered.set()
        assert proceed.wait(3)

    monkeypatch.setattr(pc_controller_base.PcControllerBase, 'btn_press', delayed)
    dispatch = ButtonDispatch()

    def press() -> None:
        with bind_run_input(owner, token), dispatch.bind():
            controller.btn_press('a')

    worker = Thread(target=press)
    worker.start()
    try:
        assert entered.wait(2)
        assert dispatch.managed_hold is None
        dispatch.cancelled.set()
        with dispatch.bind(cleanup=True):
            controller.btn_release('a')
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert writes == ['key down 4\n', 'key up 4\n']
    assert dispatch.managed_hold is None
    assert not owner.failed(token)


def test_stale_dispatch_cannot_release_replacement_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.controller import pc_controller_base
    from zzz_od.controller import zzz_pc_controller
    from zzz_od.controller.button_dispatch import ButtonDispatch

    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    controller = object.__new__(zzz_pc_controller.ZPcController)
    controller._managed_run_input = (owner, token)
    controller._mac_virtual_hid_lock = Lock()
    controller._mac_virtual_hid_mouse = mouse
    controller._mac_virtual_hid_closed = False
    controller._mac_virtual_hid_pinned = False
    controller.game_win = SimpleNamespace(is_win_active=True)
    monkeypatch.setattr(controller, '_route_touch_key', lambda *args: False)
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(zzz_pc_controller, 'sys', SimpleNamespace(platform='darwin'))
    old, new = ButtonDispatch(), ButtonDispatch()
    with bind_run_input(owner, token), old.bind():
        controller.btn_press('a')
    old_hold = old.managed_hold
    with old.bind(cleanup=True):
        controller.btn_release('a')
    with bind_run_input(owner, token), new.bind():
        controller.btn_press('a')
    old.managed_hold = old_hold
    with pytest.raises(RunInputRejected), old.bind(cleanup=True):
        controller.btn_release('a')
    assert writes == ['key down 4\n', 'key up 4\n', 'key down 4\n']
    with new.bind(cleanup=True):
        controller.btn_release('a')
    assert writes[-1] == 'key up 4\n'
    assert not owner.failed(token)
