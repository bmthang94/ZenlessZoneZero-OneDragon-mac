"""Fail closed before admitting the explicitly requested Remielle P3 run."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from typing import TYPE_CHECKING

from one_dragon.base.controller.pc_screenshot.pil_screencapper import PilScreencapper
from one_dragon.envs.env_config import ScreenshotMethodEnum
from zzz_od.auto_battle.atomic_op.btn_common import AtomicBtnCommon
from zzz_od.auto_battle.atomic_op.btn_quick_assist import AtomicBtnQuickAssist
from zzz_od.auto_battle.atomic_op.state_clear import AtomicClearState
from zzz_od.auto_battle.atomic_op.state_set import AtomicSetState
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.controller.zzz_pc_controller import ZPcController

if TYPE_CHECKING:
    from one_dragon.base.conditional_operation.state_handler import StateHandler
    from zzz_od.context.zzz_context import ZContext

P3_CANONICAL_SHA256 = 'a064d07ee39c05c1a6cf5e0f11b685a7ca5b33c1469dedaa18359f8fd5e1f779'
_P3_NATIVE_TYPES = {
    AtomicClearState: 333, AtomicSetState: 110, AtomicBtnCommon: 43,
    AtomicWait: 13, AtomicBtnQuickAssist: 27,
}


def is_guarded_p3_selection(operator: AutoBattleOperator) -> bool:
    """Identify the approved preset without input or a running controller."""
    try:
        encoded = json.dumps(operator._raw_data, sort_keys=True, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest() == P3_CANONICAL_SHA256
    except (TypeError, ValueError):
        return False


def verify_managed_p3(ctx: ZContext, operator: AutoBattleOperator, *, verified_selection: bool) -> None:
    """Validate the already loaded operator and handoff without performing input or capture."""
    if sys.platform != 'darwin' or not getattr(ctx, 'is_playcover_touch_ui', False):
        raise ValueError('Managed P3 requires macOS PlayCover touch mode')
    controller = ctx.controller
    if not isinstance(controller, ZPcController) or not controller.touch_ui_enabled:
        raise ValueError('Managed P3 requires the PlayCover controller')
    screenshot = controller.screenshot_controller
    pil = ScreenshotMethodEnum.PIL.value.value
    if screenshot.active_strategy_name != pil or not isinstance(screenshot.strategies.get(pil), PilScreencapper):
        raise ValueError('Managed P3 requires the initialized PlayCover capture strategy')
    handoff = getattr(ctx.run_context, 'input_handoff', None)
    if handoff is not None:
        raise ValueError('Managed P3 does not support this input handoff host')
    if not verified_selection or not isinstance(operator, AutoBattleOperator) or not operator._inited:
        raise ValueError('Managed P3 requires a freshly verified native selection')
    try:
        encoded = json.dumps(operator._raw_data, sort_keys=True, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (TypeError, ValueError) as exc:
        raise ValueError('Managed P3 selection is not a canonical preset') from exc
    if hashlib.sha256(encoded).hexdigest() != P3_CANONICAL_SHA256:
        raise ValueError('Managed P3 selection does not match the approved preset')
    if (operator.auto_lock_interval != 0 or operator.auto_turn_interval != 0
            or operator.fallback_attack_enabled is not False or not operator.has_targeted_prompts):
        raise ValueError('Managed P3 runtime settings do not match the approved preset')
    if operator._input_admission is not ctx.auto_battle_context.input_admission:
        raise ValueError('Managed P3 operator belongs to a different battle context')
    counts: Counter[type] = Counter()

    def inspect_handler(handler: StateHandler) -> None:
        for operation in handler.op_list:
            counts[type(operation)] += 1
        for child in handler.sub_handlers:
            inspect_handler(child)

    for scene in operator.scenes:
        for handler in scene.handlers:
            inspect_handler(handler)
    if counts != _P3_NATIVE_TYPES:
        raise ValueError('Managed P3 native operations do not match the approved preset')
