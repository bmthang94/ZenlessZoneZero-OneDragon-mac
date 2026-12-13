from __future__ import annotations

import threading
import time
from copy import copy
from typing import TYPE_CHECKING, ClassVar

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.conditional_operation.operation_def import OperationDef
from zzz_od.auto_battle.atomic_op.btn_common import BtnRunStatus
from zzz_od.auto_battle.playcover_prompts import PromptAction
from zzz_od.controller.button_dispatch import ButtonDispatch

if TYPE_CHECKING:
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext


class AtomicBtnQuickAssist(AtomicOp):

    OP_NAME: ClassVar[str] = '按键-快速支援'

    def __init__(self, ctx: AutoBattleContext, op_def: OperationDef):
        self.ctx: AutoBattleContext = ctx

        self.pre_delay: float = op_def.pre_delay
        self.post_delay: float = op_def.post_delay
        self.target: str | None = op_def.original_data.get('prompt_agent')
        self.prompt_action: PromptAction = PromptAction(op_def.op_name)

        AtomicOp.__init__(self, op_name=op_def.op_name)

        self._dispatch: ButtonDispatch = ButtonDispatch()
        self._status: BtnRunStatus = BtnRunStatus.WAIT
        self._update_lock: threading.Lock = threading.Lock()

    def for_execution(self) -> AtomicBtnQuickAssist:
        """A stopped worker must never suppress a later assist."""
        action = copy(self)
        action._dispatch = ButtonDispatch()
        action._update_lock = threading.Lock()
        action._status = BtnRunStatus.WAIT
        return action

    def execute(self) -> None:
        with self._update_lock:
            if self._status != BtnRunStatus.WAIT:
                return
            self._status = BtnRunStatus.RUNNING

        if self._status == BtnRunStatus.RUNNING and self.pre_delay > 0:
            time.sleep(self.pre_delay)

        if self._status == BtnRunStatus.RUNNING:
            with self._dispatch.bind():
                if self.target is None:
                    self.ctx.quick_assist()
                else:
                    self.ctx.targeted_prompt(self.prompt_action, self.target)

        if self._status == BtnRunStatus.RUNNING and self.post_delay > 0:
            time.sleep(self.post_delay)

        with self._update_lock:
            if self._status == BtnRunStatus.RUNNING:
                self._status = BtnRunStatus.WAIT

    def stop(self) -> None:
        with self._update_lock:
            self._dispatch.cancelled.set()
            self._status = BtnRunStatus.STOP
