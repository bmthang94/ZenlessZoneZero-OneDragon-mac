from __future__ import annotations

import threading
import time
from collections.abc import Callable
from copy import copy
from enum import IntEnum, StrEnum
from functools import partial
from time import time as wall_time
from typing import TYPE_CHECKING, ClassVar

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.controller.macos_vhid import MouseClickTrace, observe_mouse_input
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum
from zzz_od.controller.button_dispatch import (
    ButtonDispatch,
    check_dispatch,
    playcover_trace_enabled,
    trace_playcover,
)

if TYPE_CHECKING:
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext


class BtnWayEnum(StrEnum):

    PRESS = '按下'
    RELEASE = '松开'
    TAP = '点按'

    @classmethod
    def from_value(cls, value: str):
        if value is not None:
            for btn_way in BtnWayEnum:
                if btn_way.value == value:
                    return btn_way

        return None


class BtnRunStatus(IntEnum):

    WAIT = 0
    RUNNING = 1
    STOP = 2


class AtomicBtnCommon(AtomicOp):

    def __init__(self, ctx: AutoBattleContext, op_def: OperationDef):
        op_name = op_def.op_name

        self.ctx: AutoBattleContext = ctx
        self.btn_name: str = op_name[op_name.index('-')+1:]
        self.btn_way: BtnWayEnum = BtnWayEnum.from_value(op_def.btn_way)
        self.is_press: bool = self.btn_way == BtnWayEnum.PRESS
        self.press_time: float = op_def.btn_press
        self.is_release: bool = self.btn_way == BtnWayEnum.RELEASE
        self.repeat_times: int = op_def.btn_repeat_times
        self.pre_delay: float = op_def.pre_delay
        self.post_delay: float = op_def.post_delay
        AtomicOp.__init__(self, op_name=op_name,
                          async_op=self.is_press and self.press_time is None)

        self._dispatch: ButtonDispatch = ButtonDispatch()
        self._status: BtnRunStatus = BtnRunStatus.WAIT
        self._update_lock: threading.Lock = threading.Lock()
        self._held: bool = False
        self.after_chain_tap: bool = (
            op_name == BattleStateEnum.BTN_SWITCH_NEXT.value and 'after_chain_target' in op_def.original_data
        )
        self._method: Callable[[bool, float | None, bool], bool | None] = None
        self._trace_button: bool = op_name in (
            BattleStateEnum.BTN_DODGE.value,
            BattleStateEnum.BTN_SWITCH_NORMAL_ATTACK.value,
            BattleStateEnum.BTN_SWITCH_SPECIAL_ATTACK.value,
            BattleStateEnum.BTN_SWITCH_NEXT.value,
            BattleStateEnum.BTN_ULTIMATE.value,
        )
        self._trace_button_input: bool = op_name in (
            BattleStateEnum.BTN_DODGE.value,
            BattleStateEnum.BTN_ULTIMATE.value,
        )
        self.trace_cue_name: str | None = None
        self.trace_cue_recorded_at: float | None = None
        if op_name == BattleStateEnum.BTN_DODGE.value:
            self._method = self.ctx.dodge
        elif op_name == BattleStateEnum.BTN_SWITCH_NEXT.value:
            if self.after_chain_tap:
                target = op_def.original_data['after_chain_target']
                if not isinstance(target, str) or not target or self.is_press or self.is_release or self.repeat_times != 1:
                    raise ValueError('A post-Chain Next requires one tap and its expected target.')
                self._method = partial(self.ctx.switch_next, after_chain_target=target)
            else:
                self._method = self.ctx.switch_next
        elif op_name == BattleStateEnum.BTN_SWITCH_PREV.value:
            self._method = self.ctx.switch_prev
        elif op_name == BattleStateEnum.BTN_SWITCH_BACKUP.value:
            self._method = self.ctx.switch_backup
        elif op_name == BattleStateEnum.BTN_SWITCH_NORMAL_ATTACK.value:
            self._method = self.ctx.normal_attack
        elif op_name == BattleStateEnum.BTN_SWITCH_SPECIAL_ATTACK.value:
            self._method = self.ctx.special_attack
        elif op_name == BattleStateEnum.BTN_ULTIMATE.value:
            self._method = self.ctx.ultimate
        elif op_name == BattleStateEnum.BTN_CHAIN_LEFT.value:
            self._method = self.ctx.chain_left
        elif op_name == BattleStateEnum.BTN_CHAIN_RIGHT.value:
            self._method = self.ctx.chain_right
        elif op_name == BattleStateEnum.BTN_CHAIN_CANCEL.value:
            self._method = self.ctx.chain_cancel
        elif op_name == BattleStateEnum.BTN_MOVE_W.value:
            self._method = self.ctx.move_w
        elif op_name == BattleStateEnum.BTN_MOVE_S.value:
            self._method = self.ctx.move_s
        elif op_name == BattleStateEnum.BTN_MOVE_A.value:
            self._method = self.ctx.move_a
        elif op_name == BattleStateEnum.BTN_MOVE_D.value:
            self._method = self.ctx.move_d
        elif op_name == BattleStateEnum.BTN_LOCK.value:
            self._method = self.ctx.lock
        else:
            raise ValueError(f'非法按键 {self.btn_name}')

    def for_execution(self) -> AtomicBtnCommon:
        """Keep the native binding but isolate cancellation from the next match."""
        action = copy(self)
        action._dispatch = ButtonDispatch()
        action._update_lock = threading.Lock()
        action._status = BtnRunStatus.WAIT
        action._held = False
        return action

    def for_recovery_frame(self, captured_at: float) -> AtomicBtnCommon:
        action = copy(self)
        action._method = partial(self._method, after_chain_frame=captured_at)
        return action

    def execute(self) -> bool | None:
        with self._update_lock:
            if self._status != BtnRunStatus.WAIT:
                return
            self._status = BtnRunStatus.RUNNING

        dispatched = False
        for _i in range(self.repeat_times):
            if self._status != BtnRunStatus.RUNNING:
                break

            if self.pre_delay > 0:
                time.sleep(self.pre_delay)

            with self._update_lock:
                if self._status != BtnRunStatus.RUNNING:
                    return
                held_before = self._held
                self._held = self.is_press

            # Timed presses block here. Stop must be able to release them.
            if (self._trace_button and not self.is_release and playcover_trace_enabled()
                    and getattr(self.ctx.ctx.controller, 'touch_ui_enabled', False) is True):
                self._dispatch.trace_request(
                    self.op_name, self.press_time, 'press' if self.is_press else 'tap',
                )
            result = None
            trace_input = (
                self._trace_button_input and playcover_trace_enabled()
                and getattr(self.ctx.ctx.controller, 'touch_ui_enabled', False) is True
            )
            click_trace = MouseClickTrace() if trace_input else None
            attempted_at = wall_time() if trace_input else None
            try:
                with self._dispatch.bind():
                    if click_trace is None:
                        result = self._method(
                            press=self.is_press,
                            press_time=self.press_time,
                            release=self.is_release,
                        )
                    else:
                        with observe_mouse_input(check_dispatch, click_trace=click_trace):
                            result = self._method(
                                press=self.is_press,
                                press_time=self.press_time,
                                release=self.is_release,
                            )
                    dispatched = True
            finally:
                if click_trace is not None:
                    fields = {
                        'input_id': self._dispatch.trace_id,
                        'action': self.op_name,
                        'attempted_at': attempted_at,
                        'submitted_at': click_trace.write_attempted_at,
                        'acknowledged': click_trace.outcome == 'acknowledged',
                        'outcome': click_trace.outcome,
                        'written_at': click_trace.written_at,
                        'reply_at': click_trace.reply_at,
                        'returned_at': wall_time(),
                    }
                    if self.trace_cue_name is not None:
                        fields['cue_state'] = self.trace_cue_name
                        fields['cue_recorded_at'] = self.trace_cue_recorded_at
                    trace_playcover('button_input', **fields)
            if (self.is_press or self.after_chain_tap) and result is False:
                with self._update_lock:
                    if self._status == BtnRunStatus.RUNNING:
                        self._held = held_before
                return False
            # Cancellation at the HID check exits bind before dispatch. An
            # earlier continuous press in this sequence still needs its release.
            if self.press_time is not None or not dispatched:
                with self._update_lock:
                    self._held = False

            if self._status == BtnRunStatus.RUNNING and self.post_delay > 0:
                time.sleep(self.post_delay)

        with self._update_lock:
            if self._status == BtnRunStatus.RUNNING:
                self._status = BtnRunStatus.WAIT

    def signal_stop(self) -> None:
        """Cancel a queued or preparing input without waiting for controller cleanup."""
        with self._update_lock:
            trace_id = self._dispatch.trace_id if not self._dispatch.cancelled.is_set() else None
            self._dispatch.cancelled.set()
            self._status = BtnRunStatus.STOP
        if trace_id is not None:
            trace_playcover('input_stop_requested', input_id=trace_id)

    def stop(self) -> None:
        self.signal_stop()
        with self._update_lock:
            release, self._held = self._held, False

        if release:
            with self._dispatch.bind(cleanup=True):
                self._method(release=True)


class AtomicSplitAttack(AtomicBtnCommon):
    """Preserve legacy Down and Release names and share native button cancellation."""

    attack: ClassVar[BattleStateEnum]

    def __init__(
        self,
        ctx: AutoBattleContext,
        press: bool = False,
        press_time: float | None = None,
        release: bool = False,
    ) -> None:
        way = BtnWayEnum.TAP
        if press:
            way = BtnWayEnum.PRESS
        elif release:
            way = BtnWayEnum.RELEASE
        operation = OperationDef(
            {'op_name': self.attack.value, 'way': way.value, 'press': press_time}
        )
        super().__init__(ctx, operation)
        self.press: bool = press
        self.release: bool = release
        if press or release:
            self.op_name += way.value
