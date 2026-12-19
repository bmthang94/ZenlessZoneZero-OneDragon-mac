from threading import Event, Lock, Thread
import time
from typing import Any

import pytest
from test_combo_observations import Session
from test_run_input_boundary import mouse_with_fake_pipe

from one_dragon.base.controller.pc_controller_base import PcControllerBase
from one_dragon.base.operation.run_input_admission import RunInputRejected
from zzz_od.application.battle_assistant.combo_editor.model import Step

pytest_plugins = ('test_combo_observations',)


def make_controller() -> tuple[PcControllerBase, list[str]]:
    mouse, writes = mouse_with_fake_pipe()
    controller = object.__new__(PcControllerBase)
    controller._mac_virtual_hid_lock = Lock()
    controller._mac_virtual_hid_closed = False
    controller._mac_virtual_hid_pinned = False
    controller._mac_virtual_hid_mouse = mouse
    controller._managed_run_input = None
    return controller, writes


def prepare(session: Session) -> tuple[PcControllerBase, list[str], Any]:
    controller, writes = make_controller()
    battle = session.battle
    battle.ctx.controller = controller
    battle._managed_launch_enabled = True
    battle.stop_context = lambda: None

    def basic(**kwargs: Any) -> None:
        if not kwargs.get('release'):
            controller._get_mac_virtual_hid_mouse().click()
            session.done.set()

    battle.normal_attack = basic
    op = session.load([Step('basic')], trigger=True)
    return controller, writes, op


def test_actual_launch_binds_helper_before_worker_input(session: Session) -> None:
    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    assert op.is_running
    assert controller._managed_run_input == (battle.input_admission, op._input_token)
    with pytest.raises(RunInputRejected):
        controller._get_mac_virtual_hid_mouse().click()
    assert session.observe('remielle', 'remielle')
    session.trigger()
    assert session.done.wait(2)
    assert writes == ['click 1 100\n']
    battle.stop_auto_battle()


def test_stop_during_registration_aborts_without_bulk_release(session: Session) -> None:
    controller, writes, op = prepare(session)
    battle = session.battle
    entered, proceed = Event(), Event()
    original = controller.register_run_input

    def register(owner: Any, token: Any) -> None:
        original(owner, token)
        entered.set()
        assert proceed.wait(3)

    controller.register_run_input = register
    worker = Thread(target=battle.resume_auto_battle)
    worker.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RunInputRejected):
            controller._get_mac_virtual_hid_mouse().click()
        battle.stop_auto_battle()
        assert not battle.input_admission.can_start()
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert not op.is_running and not writes
    assert controller._managed_run_input is None
    assert battle.input_admission.can_start()


def test_rejected_scheduler_detaches_only_pending_run(session: Session) -> None:
    controller, writes, op = prepare(session)
    cleanup_calls: list[str] = []
    session.battle.stop_context = lambda: cleanup_calls.append('cleanup')
    op.start_running_async = lambda **kwargs: False
    session.battle.resume_auto_battle()
    session.battle.stop_auto_battle()
    assert not writes
    assert not cleanup_calls
    assert controller._managed_run_input is None
    assert session.battle.input_admission.can_start()


def test_rejected_scheduler_keeps_helper_enrolled_until_worker_finishes(session: Session) -> None:
    controller, writes, op = prepare(session)
    battle = session.battle
    detached = Event()
    original_detach = controller.detach_run_input
    leases = []

    def start(**kwargs: Any) -> bool:
        lease = battle.input_admission.acquire_lifetime(kwargs['managed_token'])
        assert lease is not None
        leases.append(lease)
        return False

    def detach(*args: Any, **kwargs: Any) -> bool:
        result = original_detach(*args, **kwargs)
        detached.set()
        return result

    op.start_running_async = start
    controller.detach_run_input = detach
    battle.resume_auto_battle()
    assert controller._managed_run_input is not None
    assert not battle.input_admission.can_start()
    with pytest.raises(RunInputRejected):
        controller._get_mac_virtual_hid_mouse().click()
    leases[0].release()
    assert detached.wait(3)
    assert controller._managed_run_input is None
    assert battle.input_admission.can_start()
    assert not writes


def test_controller_replaced_during_preparation_detaches_original(session: Session) -> None:
    controller, writes, op = prepare(session)
    replacement, other_writes = make_controller()
    battle = session.battle
    entered, proceed = Event(), Event()
    original = controller.register_run_input

    def register(owner: Any, token: Any) -> None:
        original(owner, token)
        entered.set()
        assert proceed.wait(3)

    controller.register_run_input = register
    worker = Thread(target=battle.resume_auto_battle)
    worker.start()
    try:
        assert entered.wait(2)
        battle.ctx.controller = replacement
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert not op.is_running
    assert controller._managed_run_input is None
    assert replacement._managed_run_input is None
    assert not writes and not other_writes
    assert battle.input_admission.can_start()


def test_two_launches_reserve_only_one_owner(session: Session) -> None:
    controller, writes, op = prepare(session)
    battle = session.battle
    entered, proceed = Event(), Event()
    original = controller.register_run_input
    calls: list[object] = []

    def register(owner: Any, token: Any) -> None:
        calls.append(token)
        original(owner, token)
        entered.set()
        assert proceed.wait(3)

    controller.register_run_input = register
    first = Thread(target=battle.resume_auto_battle)
    first.start()
    try:
        assert entered.wait(2)
        second = Thread(target=battle.resume_auto_battle)
        second.start()
        second.join(2)
        assert not second.is_alive()
        assert len(calls) == 1
    finally:
        proceed.set()
        first.join(3)
    assert not first.is_alive()
    assert op.is_running and not writes
    battle.stop_auto_battle()


def test_lazy_helper_is_enrolled_before_first_managed_write(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.controller import pc_controller_base

    controller, _, op = prepare(session)
    mouse, writes = mouse_with_fake_pipe()
    controller._mac_virtual_hid_mouse = None
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', lambda: mouse)
    battle = session.battle
    battle.resume_auto_battle()
    assert op.is_running
    with pytest.raises(RunInputRejected):
        controller._get_mac_virtual_hid_mouse().click()
    assert session.observe('remielle', 'remielle')
    session.trigger()
    assert session.done.wait(2)
    assert writes == ['click 1 100\n']
    battle.stop_auto_battle()


def test_old_native_ack_blocks_restart_and_late_stop_cannot_cancel_new_run(session: Session) -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_input

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    old = op._input_token
    entered, proceed = Event(), Event()
    mouse = controller._mac_virtual_hid_mouse

    def reply(timeout: float) -> str:
        entered.set()
        assert proceed.wait(3)
        return 'OK'

    mouse._read_line = reply

    def send() -> None:
        with bind_run_input(battle.input_admission, old):
            mouse.click()

    worker = Thread(target=send)
    worker.start()
    try:
        assert entered.wait(2)
        battle.stop_auto_battle()
        battle._managed_cleanup_future.result(timeout=2)
        battle.resume_auto_battle()
        assert not op.is_running
        assert op._input_token is old
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert writes == ['click 1 100\n']
    if op._task_future is not None:
        op._task_future.result(timeout=3)
    assert battle.input_admission.wait_closed_idle(old, lambda callback: callback()).result(timeout=3)
    battle.resume_auto_battle()
    assert op.is_running and op._input_token is not old
    battle._stop_managed_operator(op, old)
    assert op.is_running
    battle.stop_auto_battle()


def test_actual_managed_launch_context_cleanup_releases_owned_hold(session: Session) -> None:
    from one_dragon.base.operation.run_input_admission import bind_run_input

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    mouse = controller._get_mac_virtual_hid_mouse()
    with bind_run_input(battle.input_admission, op._input_token):
        mouse.press()
    battle.stop_context = lambda: mouse.release()
    op.stop_running()
    battle._managed_cleanup_future.result(timeout=3)
    assert writes == ['press 1 0\n', 'release 1 0\n']
    assert not battle.input_admission.failed(op._input_token)


def test_wrong_owner_cannot_detach_live_helper(session: Session) -> None:
    from one_dragon.base.operation.run_input_admission import (
        RunInputAdmission,
        bind_run_input,
    )

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    other = RunInputAdmission()
    other_token = other.start()
    assert not controller.detach_run_input(other, other_token, pending=False)
    assert controller._managed_run_input == (battle.input_admission, op._input_token)
    with pytest.raises(RunInputRejected):
        controller._get_mac_virtual_hid_mouse().click()
    with bind_run_input(other, other_token), pytest.raises(RunInputRejected):
        controller._get_mac_virtual_hid_mouse().click()
    assert not writes
    battle.stop_auto_battle()


def test_launch_initialization_failure_releases_reservation(session: Session) -> None:
    controller, writes, op = prepare(session)
    battle = session.battle
    battle.init_battle_context = lambda: (_ for _ in ()).throw(RuntimeError('initialization failed'))
    with pytest.raises(RuntimeError, match='initialization failed'):
        battle.start_auto_battle()
    assert not op.is_running and not writes
    assert controller._managed_run_input is None
    assert battle.input_admission.can_start()


def test_existing_helper_owned_by_another_run_rejects_launch_without_detaching_it(session: Session) -> None:
    from one_dragon.base.operation.run_input_admission import RunInputAdmission

    controller, writes, op = prepare(session)
    other = RunInputAdmission()
    other_token = other.start()
    controller._mac_virtual_hid_mouse.enroll_run_input(other, other_token)
    with pytest.raises(RunInputRejected):
        session.battle.resume_auto_battle()
    assert not op.is_running and not writes
    assert controller._managed_run_input is None
    assert controller._mac_virtual_hid_mouse._run_input_binding == (other, other_token)
    assert session.battle.input_admission.can_start()


def test_busy_existing_helper_rejects_launch_without_waiting(session: Session) -> None:
    controller, writes, op = prepare(session)
    mouse = controller._mac_virtual_hid_mouse
    mouse._lock.acquire()
    try:
        with pytest.raises(RunInputRejected, match='busy'):
            session.battle.resume_auto_battle()
    finally:
        mouse._lock.release()
    assert not op.is_running and not writes
    assert controller._managed_run_input is None
    assert session.battle.input_admission.can_start()


@pytest.mark.parametrize(('key', 'prefix', 'number'), [('a', 'key', 4), ('shift', 'mod', 2)])
def test_timed_keyboard_and_stop_share_the_original_hold(
    session: Session, monkeypatch: pytest.MonkeyPatch, key: str, prefix: str, number: int,
) -> None:
    from types import SimpleNamespace

    from one_dragon.base.controller import pc_controller_base
    from one_dragon.base.operation.run_input_admission import (
        RunInputRevoked,
        bind_run_input,
    )

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    controller.game_win = SimpleNamespace(is_win_active=True)
    controller._before_hid_input = lambda: None
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    entered, proceed = Event(), Event()

    def sleep(duration: float) -> None:
        entered.set()
        assert proceed.wait(3)

    monkeypatch.setattr(pc_controller_base, 'time', SimpleNamespace(sleep=sleep))
    errors: list[BaseException] = []

    def press() -> None:
        try:
            with bind_run_input(battle.input_admission, op._input_token):
                controller.btn_press(key, 1)
        except BaseException as exc:
            errors.append(exc)

    worker = Thread(target=press)
    worker.start()
    try:
        assert entered.wait(2)
        battle.stop_context = lambda: controller.btn_release(key)
        battle.stop_auto_battle()
        battle._managed_cleanup_future.result(timeout=3)
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert writes == [f'{prefix} down {number}\n', f'{prefix} up {number}\n']
    assert len(errors) == 1 and isinstance(errors[0], RunInputRevoked)
    assert not battle.input_admission.failed(op._input_token)


def test_bulk_cleanup_unheld_key_is_local_noop_on_exact_helper(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from one_dragon.base.controller import pc_controller_base

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    controller.game_win = SimpleNamespace(is_win_active=False, active=lambda: pytest.fail('activated window'))
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    battle.stop_context = lambda: controller.btn_release('a')
    battle.stop_auto_battle()
    battle._managed_cleanup_future.result(timeout=3)
    assert not writes
    assert not battle.input_admission.failed(op._input_token)


def test_managed_stop_returns_while_release_waits_without_scheduler_locks(session: Session) -> None:
    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )
    from one_dragon.base.operation.run_input_admission import bind_run_input

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    token = op._input_token
    mouse = controller._get_mac_virtual_hid_mouse()
    with bind_run_input(battle.input_admission, token):
        mouse.press()
    entered, proceed = Event(), Event()

    def reply(timeout: float) -> str:
        entered.set()
        assert proceed.wait(3)
        return 'OK'

    mouse._read_line = reply

    class HeldOperation(AtomicOp):
        def stop(self) -> None:
            mouse.release()

    executor = OperationExecutor([HeldOperation('held')], 0, battle.input_admission, token)
    executor.running = True
    executor._current_op = executor.op_list[0]
    with op._task_lock:
        op.running_executor = executor
    try:
        battle.stop_auto_battle()
        assert entered.wait(2)
        assert op._task_lock.acquire(blocking=False)
        op._task_lock.release()
        assert executor._op_lock.acquire(blocking=False)
        executor._op_lock.release()
        battle.stop_auto_battle()
        battle.resume_auto_battle()
        assert battle.input_admission.start() is None
    finally:
        proceed.set()
    battle._managed_cleanup_future.result(timeout=3)
    assert writes == ['press 1 0\n', 'release 1 0\n']


def test_scheduler_owned_release_finishes_before_stop_context(session: Session) -> None:
    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )
    from one_dragon.base.operation.run_input_admission import (
        bind_run_hold,
        bind_run_input,
    )

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    token = op._input_token
    mouse = controller._get_mac_virtual_hid_mouse()
    with bind_run_input(battle.input_admission, token):
        mouse.press()
    hold = mouse.capture_run_hold('mouse:1')
    assert hold is not None
    entered, proceed = Event(), Event()
    cleanup_calls: list[str] = []

    def reply(timeout: float) -> str:
        entered.set()
        assert proceed.wait(3)
        return 'OK'

    mouse._read_line = reply

    class FailedOperation(AtomicOp):
        def execute(self) -> bool:
            return False

        def stop(self) -> None:
            with bind_run_hold(hold):
                mouse.release()

    executor = OperationExecutor([FailedOperation('failed')], 0, battle.input_admission, token,
                                 managed_cleanup=True)
    with op._task_lock:
        op.running_executor = executor
    battle.stop_context = lambda: cleanup_calls.append('context')
    outer = executor.run_async()
    try:
        assert entered.wait(2)
        assert executor._op_lock.acquire(blocking=False)
        executor._op_lock.release()
        battle.stop_auto_battle()
        battle.stop_auto_battle()
        assert not battle._managed_cleanup_future.done()
        assert not cleanup_calls
        assert battle.input_admission.start() is None
    finally:
        proceed.set()
    assert outer.result(timeout=3) is False
    battle._managed_cleanup_future.result(timeout=3)
    assert cleanup_calls == ['context']
    assert writes == ['press 1 0\n', 'release 1 0\n']


def test_bulk_release_without_lazy_helper_does_not_create_one(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from one_dragon.base.controller import pc_controller_base

    controller, _, op = prepare(session)
    controller._mac_virtual_hid_mouse = None
    battle = session.battle
    battle.resume_auto_battle()
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', lambda: pytest.fail('created a helper'))
    battle.stop_context = lambda: controller.btn_release('a')
    battle.stop_auto_battle()
    battle._managed_cleanup_future.result(timeout=3)
    assert controller._mac_virtual_hid_mouse is None
    assert not battle.input_admission.failed(op._input_token)


def test_stop_first_waits_for_late_press_ack_before_finishing(session: Session) -> None:
    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )
    from one_dragon.base.operation.run_input_admission import bind_run_hold

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    token = op._input_token
    mouse = controller._get_mac_virtual_hid_mouse()
    entered, proceed = Event(), Event()
    replies = 0

    def reply(timeout: float) -> str:
        nonlocal replies
        replies += 1
        if replies == 1:
            entered.set()
            assert proceed.wait(3)
        return 'OK'

    mouse._read_line = reply

    class Press(AtomicOp):
        def execute(self) -> None:
            mouse.press()

        def stop(self) -> None:
            hold = mouse.capture_run_hold('mouse:1')
            assert hold is not None
            with bind_run_hold(hold):
                mouse.release()

    executor = OperationExecutor([Press('press')], 0, battle.input_admission, token, managed_cleanup=True)
    with op._task_lock:
        op.running_executor = executor
    outer = executor.run_async()
    try:
        assert entered.wait(2)
        battle.stop_auto_battle()
        battle.stop_auto_battle()
        assert not battle._managed_cleanup_future.done()
        assert battle.input_admission.start() is None
        assert executor._op_lock.acquire(blocking=False)
        executor._op_lock.release()
    finally:
        proceed.set()
    battle._managed_cleanup_future.result(timeout=3)
    assert outer.result(timeout=3) is False
    assert writes == ['press 1 0\n', 'release 1 0\n']


def test_saturated_existing_cleanup_executor_keeps_stop_unconfirmed(
    session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from zzz_od.auto_battle import auto_battle_context

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    entered, proceed = Event(), Event()

    def occupy() -> None:
        entered.set()
        assert proceed.wait(3)

    with ThreadPoolExecutor(max_workers=1) as executor:
        occupied = executor.submit(occupy)
        try:
            assert entered.wait(2)
            monkeypatch.setattr(auto_battle_context, '_battle_state_check_executor', executor)
            battle.stop_auto_battle()
            battle._managed_cleanup_future.result(timeout=3)
            assert battle.input_admission.start() is None
            assert not writes
        finally:
            proceed.set()
        occupied.result(timeout=3)
        battle._managed_cleanup_future.result(timeout=3)
    assert not op.is_running
    assert controller._managed_run_input is not None


def test_scheduler_first_uses_dispatch_owned_keyboard_release(
    session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )
    from one_dragon.base.controller import pc_controller_base
    from zzz_od.controller import zzz_pc_controller
    from zzz_od.controller.button_dispatch import ButtonDispatch

    controller, writes, op = prepare(session)
    controller.__class__ = zzz_pc_controller.ZPcController
    controller.game_win = SimpleNamespace(is_win_active=True)
    monkeypatch.setattr(controller, '_route_touch_key', lambda *args: False)
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(zzz_pc_controller, 'sys', SimpleNamespace(platform='darwin'))
    battle = session.battle
    battle.resume_auto_battle()
    token = op._input_token
    mouse = controller._get_mac_virtual_hid_mouse()
    entered, proceed = Event(), Event()
    calls = 0

    def reply(timeout: float) -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            assert proceed.wait(3)
        return 'OK'

    mouse._read_line = reply
    dispatch = ButtonDispatch()

    class FailedKey(AtomicOp):
        def execute(self) -> bool:
            with dispatch.bind():
                controller.btn_press('a')
            return False

        def stop(self) -> None:
            dispatch.cancelled.set()
            with dispatch.bind(cleanup=True):
                controller.btn_release('a')

    executor = OperationExecutor([FailedKey('failed key')], 0, battle.input_admission, token,
                                 managed_cleanup=True)
    with op._task_lock:
        op.running_executor = executor
    outer = executor.run_async()
    try:
        assert entered.wait(2)
        battle.stop_auto_battle()
        assert not battle._managed_cleanup_future.done()
        assert battle.input_admission.start() is None
        assert executor._op_lock.acquire(blocking=False)
        executor._op_lock.release()
    finally:
        proceed.set()
    assert outer.result(timeout=3) is False
    battle._managed_cleanup_future.result(timeout=3)
    assert writes == ['key down 4\n', 'key up 4\n']


def test_controller_replaced_after_start_fails_owned_cleanup(session: Session) -> None:
    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    replacement, other_writes = make_controller()
    battle.ctx.controller = replacement
    battle.stop_auto_battle()
    with pytest.raises(RunInputRejected, match='replaced'):
        battle._managed_cleanup_future.result(timeout=3)
    assert not writes and not other_writes
    assert battle.input_admission.failed(op._input_token)
    assert controller._managed_run_input is not None
    assert battle.input_admission.start() is None


def test_post_stop_ack_cannot_finish_before_queued_cleanup_claim(
    session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from one_dragon.base.conditional_operation.atomic_op import AtomicOp
    from one_dragon.base.conditional_operation.operation_executor import (
        OperationExecutor,
    )
    from one_dragon.base.operation.run_input_admission import bind_run_hold
    from zzz_od.auto_battle import auto_battle_context

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    mouse = controller._get_mac_virtual_hid_mouse()
    ack_entered, ack_proceed, occupied, release_pool = Event(), Event(), Event(), Event()
    replies = 0

    def reply(timeout: float) -> str:
        nonlocal replies
        replies += 1
        if replies == 1:
            ack_entered.set()
            assert ack_proceed.wait(3)
        return 'OK'

    mouse._read_line = reply

    class Press(AtomicOp):
        def execute(self) -> None:
            mouse.press()

        def stop(self) -> None:
            hold = mouse.capture_run_hold('mouse:1')
            assert hold is not None
            with bind_run_hold(hold):
                mouse.release()

    executor = OperationExecutor([Press('press')], 0, battle.input_admission, op._input_token,
                                 managed_cleanup=True)
    with op._task_lock:
        op.running_executor = executor
    outer = executor.run_async()
    with ThreadPoolExecutor(max_workers=1) as pool:
        def occupy() -> None:
            occupied.set()
            assert release_pool.wait(3)

        blocking = pool.submit(occupy)
        try:
            assert occupied.wait(2) and ack_entered.wait(2)
            monkeypatch.setattr(auto_battle_context, '_battle_state_check_executor', pool)
            battle.stop_auto_battle()
            ack_proceed.set()
            assert outer.result(timeout=3) is False
            assert writes == ['press 1 0\n', 'release 1 0\n']
            battle._managed_cleanup_future.result(timeout=3)
        finally:
            ack_proceed.set()
            release_pool.set()
        blocking.result(timeout=3)
        battle._managed_cleanup_future.result(timeout=3)


def test_managed_controller_rejects_unbound_cursor_before_moving(
    session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from one_dragon.base.controller import pc_controller_base
    from one_dragon.base.operation.run_input_admission import bind_run_input

    controller, _, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    moves: list[tuple[int, int]] = []
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(pc_controller_base.pyautogui, 'moveTo', lambda x, y: moves.append((x, y)))
    with pytest.raises(RunInputRejected):
        controller._move_cursor_owned(1, 2)
    with bind_run_input(battle.input_admission, op._input_token):
        controller._move_cursor_owned(3, 4)
    assert moves == [(3, 4)]
    battle.stop_auto_battle()
    battle._managed_cleanup_future.result(timeout=3)


def test_managed_focus_and_text_are_not_available_without_owner(
    session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from one_dragon.base.controller import pc_controller_base
    from one_dragon.base.operation.run_input_admission import bind_run_input

    controller, _, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    calls: list[str] = []
    controller.game_win = SimpleNamespace(active=lambda: calls.append('focus'))
    monkeypatch.setattr(pc_controller_base, 'sys', SimpleNamespace(platform='darwin'))
    with pytest.raises(RunInputRejected):
        controller._activate_owned()
    with pytest.raises(RunInputRejected):
        controller.input_str('example')
    with bind_run_input(battle.input_admission, op._input_token):
        controller._activate_owned()
    assert calls == ['focus']
    battle.stop_auto_battle()
    battle._managed_cleanup_future.result(timeout=3)


def test_periodic_completion_callback_is_independent_of_scene_future(session: Session, monkeypatch) -> None:
    controller, writes, op = prepare(session)
    battle = session.battle
    owner = battle.input_admission
    entered, proceed = Event(), Event()
    original = owner._release
    def delayed(lease, *, failed, terminal):
        if lease._lifetime and terminal:
            entered.set()
            assert proceed.wait(3)
        return original(lease, failed=failed, terminal=terminal)
    monkeypatch.setattr(owner, '_release', delayed)
    battle.resume_auto_battle(); token = op._input_token
    try:
        battle.stop_auto_battle()
        battle._managed_cleanup_future.result(timeout=3)
        assert entered.wait(2)
        if op._task_future is not None:
            op._task_future.result(timeout=3)
        assert not owner.can_retire_run(token)
        battle.resume_auto_battle()
        assert not op.is_running and op._input_token is token
    finally:
        proceed.set()
    deadline = time.monotonic() + 3
    while not owner.can_retire_run(token) and time.monotonic() < deadline:
        time.sleep(.005)
    assert owner.can_retire_run(token)
    battle.resume_auto_battle()
    assert op.is_running and op._input_token is not token
    battle.stop_auto_battle()
