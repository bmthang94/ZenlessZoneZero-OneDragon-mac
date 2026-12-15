from __future__ import annotations

from contextlib import suppress
from time import perf_counter_ns, time
from typing import TYPE_CHECKING, ClassVar

from cv2.typing import MatLike

from one_dragon.base.operation.operation_base import OperationResult
from one_dragon.base.operation.operation_edge import node_from
from one_dragon.base.operation.operation_node import operation_node
from one_dragon.base.operation.operation_round_result import OperationRoundResult
from zzz_od.application.battle_assistant.auto_battle import auto_battle_const
from zzz_od.application.battle_assistant.battle_assistant_input_mode import (
    apply_battle_assistant_input_mode,
)
from zzz_od.application.zzz_application import ZApplication
from zzz_od.auto_battle.playcover_chain_capture import capture_from_environment
from zzz_od.auto_battle.playcover_prompts import PlayCoverCaptureTiming
from zzz_od.controller.button_dispatch import playcover_trace_enabled, trace_playcover

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext


class AutoBattleApp(ZApplication):

    """自动战斗:辅助工具,按配置循环播放战斗指令(搭配手动操作的战斗)。非玩法、无独立消耗。"""

    EVENT_OP_LOADED: ClassVar[str] = '指令已加载'

    def __init__(self, ctx: ZContext):
        """
        识别后进行闪避
        """
        ZApplication.__init__(
            self,
            ctx=ctx,
            app_id=auto_battle_const.APP_ID,
            op_name=auto_battle_const.APP_NAME,
        )
        self._capture_timing: PlayCoverCaptureTiming | None = None
        self._chain_capture_paused: bool = False

    def handle_init(self) -> None:
        """
        执行前的初始化 由子类实现
        注意初始化要全面 方便一个指令重复使用
        """
        pass

    @operation_node(name='启用键鼠', is_start_node=True)
    def enable_keyboard_input(self) -> OperationRoundResult:
        """
        启用前台键鼠控制
        :return:
        """
        success, status = apply_battle_assistant_input_mode(self.ctx)
        return self.round_success(status=status) if success else self.round_fail(status=status)

    @node_from(from_name='启用键鼠')
    @operation_node(name='加载自动战斗指令')
    def load_op(self) -> OperationRoundResult:
        """
        加载战斗指令
        :return:
        """
        try:
            self.ctx.auto_battle_context.init_auto_op(
                sub_dir='auto_battle',
                op_name=self.ctx.battle_assistant_config.auto_battle_config,
            )
            self.ctx.auto_battle_context.auto_ultimate_enabled = self.ctx.battle_assistant_config.auto_ultimate_enabled
        except Exception:
            # 捕获异常，显式返回 Fail，防止框架自动重试
            return self.round_fail(status='加载指令失败')

        self.ctx.dispatch_event(
            AutoBattleApp.EVENT_OP_LOADED,
            self.ctx.auto_battle_context.auto_op,
        )
        self.ctx.auto_battle_context.start_auto_battle()
        battle = self.ctx.auto_battle_context
        self._chain_capture_paused = False
        try:
            battle._chain_frame_capture = capture_from_environment(
                battle.state_record_service.started_at,
                trace_enabled=playcover_trace_enabled() and self.ctx.is_playcover_touch_ui,
            )
        except Exception:
            battle._chain_frame_capture = None
            with suppress(Exception):
                trace_playcover('chain_capture_disabled', reason='initialization_error')
        # 只有在手动使用自动战斗指令时，才使用配置中的开关
        # 其他指令调用 start_auto_battle 时，会使用默认值 True
        self.ctx.auto_battle_context.auto_ultimate_enabled = self.ctx.battle_assistant_config.auto_ultimate_enabled

        return self.round_success()

    def screenshot(self) -> MatLike | None:
        self._capture_timing = None
        if (not playcover_trace_enabled() or not self.ctx.is_playcover_touch_ui
                or self.current_node.node is None or self.current_node.node.cn != '画面识别'):
            return super().screenshot()
        battle = self.ctx.auto_battle_context
        if not getattr(battle.auto_op, 'has_targeted_prompts', False):
            return super().screenshot()

        called_at = time()
        started_ns = perf_counter_ns()
        try:
            screen = super().screenshot()
        except Exception:
            if battle._chain_frame_capture is not None:
                with suppress(Exception):
                    battle._chain_frame_capture.note_capture_error()
            raise
        timing = PlayCoverCaptureTiming(self.last_screenshot_time, started_ns)
        timing.mark('capture_returned_ms')
        timing.fields.update(capture_called_at=called_at, captured=screen is not None,
                             session=battle.state_record_service.started_at)
        if screen is not None:
            details = self.ctx.controller.special_capture_trace(screen)
            if details is not None:
                for key in (
                    'backend', 'capture_lock_wait_ms', 'screen_capture_kit_ms', 'rgb_conversion_ms', 'capture_profile_ms',
                    'source_size_px', 'viewport_px', 'viewport_pt', 'outer_size_pt',
                ):
                    if key in details:
                        timing.fields[key] = details[key]
        self._capture_timing = timing
        battle.record_playcover_capture(timing)
        collector = battle._chain_frame_capture
        if collector is not None:
            try:
                team = battle.agent_context.team_info
                snapshot: dict[str, object] = {'generation': battle._stop_generation,
                                              'team_snapshot': 'lock_busy'}
                if team.update_agent_lock.acquire(blocking=False):
                    try:
                        snapshot['team_snapshot'] = {
                            'observed_at': team.observed_at, 'last_touch_at': team.last_touch_at,
                            'order': tuple(info.agent.agent_name if info.agent else None for info in team.agent_list),
                            'switched_at': team.switched_at,
                        }
                    finally:
                        team.update_agent_lock.release()
                collector.capture(battle.state_record_service.started_at, timing, screen, snapshot)
            except Exception:
                trace_playcover('chain_capture_dropped', reason='capture_hook_error')
        return screen

    @node_from(from_name='加载自动战斗指令')
    @operation_node(name='画面识别', mute=True)
    def check_screen(self) -> OperationRoundResult:
        """
        识别当前画面 并进行点击
        :return:
        """
        self.ctx.auto_battle_context.check_battle_state(self.last_screenshot, self.last_screenshot_time)
        interval = self.ctx.battle_assistant_config.screenshot_interval
        timing = self._capture_timing
        if timing is None:
            return self.round_wait(wait_round_time=interval)
        timing.fields['min_round_ms'] = interval * 1000
        timing.mark('round_wait_start_ms')
        try:
            return self.round_wait(wait_round_time=interval)
        finally:
            timing.mark('round_wait_end_ms')

    def handle_pause(self, e=None):
        try:
            self.ctx.auto_battle_context.stop_auto_battle()
        finally:
            self._end_chain_capture('paused')

    def handle_resume(self, e=None):
        if self.current_node.node is not None and self.current_node.node.cn == '画面识别':
            self.ctx.auto_battle_context.resume_auto_battle()
            if self._chain_capture_paused:
                with suppress(Exception):
                    trace_playcover('chain_capture_resume_uncovered', reason='capture_ended_on_pause')

    def _end_chain_capture(self, reason: str) -> None:
        battle = self.ctx.auto_battle_context
        collector = battle._chain_frame_capture
        battle._chain_frame_capture = None
        if collector is None:
            return
        if reason == 'paused':
            self._chain_capture_paused = True
        try:
            collector.export_async(end_reason=reason)
        except Exception:
            with suppress(Exception):
                trace_playcover('chain_capture_export_failed', reason='export_start_error')

    def after_operation_done(self, result: OperationResult) -> None:
        # try/finally 保证基类 after_operation_done 必跑(运行记录/通知/APPLICATION_STOP),
        # 即便 stop_auto_battle(多步收尾)抛异常也不跳过(CodeRabbit review)。
        try:
            self.ctx.auto_battle_context.stop_auto_battle()
        finally:
            self._end_chain_capture('session_ended')
            ZApplication.after_operation_done(self, result)
