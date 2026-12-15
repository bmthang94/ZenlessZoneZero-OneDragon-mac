from __future__ import annotations

import time
from typing import TYPE_CHECKING

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from zzz_od.controller.button_dispatch import playcover_trace_enabled, trace_playcover

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext

_SHIFT_TRACE_STATES = frozenset(('自定义-Shift attempted', '自定义-Shift input returned'))


class AutoBattleCustomContext:

    def __init__(self, ctx: ZContext):
        self.ctx: ZContext = ctx

    def set_state(self, state_name_list: list[str], time_diff: float, time_diff_add: float, value: int, value_add: int) -> None:
        """
        设置状态
        :param state_name_list: 状态名称列表
        :param time_diff: 状态设置时间与当前时间的便宜量
        :param value: 状态值
        :param value_add: 状态叠加值
        :return:
        """
        now = time.time()
        self._publish_states([
            StateRecord(state_name, trigger_time=now + time_diff, value=value, value_to_add=value_add , trigger_time_add = time_diff_add)
            for state_name in state_name_list
        ])

    def clear_state(self, state_name_list: list[str]) -> None:
        """
        清除状态 批量清除可以更快
        :param state_name_list: 状态名称列表
        :return:
        """
        self._publish_states([
                StateRecord(state_name, is_clear=True)
                for state_name in state_name_list
        ])

    def _publish_states(self, records: list[StateRecord]) -> None:
        service = self.ctx.auto_battle_context.state_record_service
        service.batch_update_states(records)
        if not getattr(self.ctx, 'is_playcover_touch_ui', False) or not playcover_trace_enabled():
            return
        published_at = time.time()
        for record in records:
            if record.state_name in _SHIFT_TRACE_STATES and service.latest_trace_record(
                record.state_name, include_untimed_clear=True,
            ) is record:
                recorder = service.get_state_recorder(record.state_name)
                trace_playcover(
                    'shift_state', state=record.state_name, change='clear' if record.is_clear else 'set',
                    published_at=published_at, state_at=None if record.is_clear else recorder.last_record_time,
                )
