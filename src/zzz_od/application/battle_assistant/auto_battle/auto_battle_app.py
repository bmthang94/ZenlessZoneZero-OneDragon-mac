from __future__ import annotations

import os
from contextlib import suppress
from pathlib import Path
from time import perf_counter_ns, time
from typing import TYPE_CHECKING, ClassVar

from cv2.typing import MatLike

from one_dragon.base.operation.operation_base import OperationResult
from one_dragon.base.operation.guarded_start import GuardedStartRejected
from one_dragon.base.operation.operation_edge import node_from
from one_dragon.base.operation.operation_node import operation_node
from one_dragon.base.operation.operation_round_result import OperationRoundResult
from one_dragon.utils.log_utils import log
from zzz_od.application.battle_assistant.auto_battle import auto_battle_const
from zzz_od.application.battle_assistant.auto_battle.managed_p3_scope import (
    verify_managed_p3,
)
from zzz_od.application.battle_assistant.battle_assistant_input_mode import (
    apply_battle_assistant_input_mode,
)
from zzz_od.application.zzz_application import ZApplication
from zzz_od.auto_battle.managed_run_trace import ManagedRunTrace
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
        self._managed_requested: bool = False
        self._managed_started: bool = False
        self._managed_starting: bool = False
        self._managed_finished: bool = False
        self._managed_trace: ManagedRunTrace | None = None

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
        if os.environ.get('OD_REMIELLE_GUARDED_RUN') is not None:
            try:
                self._managed_start_request.check()
            except (AttributeError, GuardedStartRejected, OSError):
                return self.round_fail(status='Managed Start is unavailable')
        success, status = apply_battle_assistant_input_mode(self.ctx)
        return self.round_success(status=status) if success else self.round_fail(status=status)

    @node_from(from_name='启用键鼠')
    @operation_node(name='加载自动战斗指令')
    def load_op(self) -> OperationRoundResult:
        """
        加载战斗指令
        :return:
        """
        battle = self.ctx.auto_battle_context
        requested = os.environ.get('OD_REMIELLE_GUARDED_RUN')
        self._managed_requested = requested is not None
        self._managed_started = False
        self._managed_finished = False
        if self._managed_requested and requested != '1':
            log.warning('Managed P3 admission refused: invalid opt-in')
            return self.round_fail(status='Managed P3 refused: invalid opt-in')
        if self._managed_requested:
            try:
                self._managed_start_request.check()
            except (AttributeError, GuardedStartRejected, OSError):
                return self.round_fail(status='Managed Start is unavailable')
        name = self.ctx.battle_assistant_config.auto_battle_config
        pending = getattr(battle, '_verified_selection', None)
        verified = pending is not None and pending[0] == name
        if self._managed_requested and not verified:
            log.warning('Managed P3 admission refused: verified selection required')
            return self.round_fail(status='Managed P3 refused: verified selection required')
        try:
            battle.init_auto_op(
                sub_dir='auto_battle',
                op_name=name,
            )
            battle.auto_ultimate_enabled = self.ctx.battle_assistant_config.auto_ultimate_enabled
            if self._managed_requested:
                verify_managed_p3(self.ctx, battle.auto_op, verified_selection=verified)
                trace_path = os.environ.get('OD_REMIELLE_GUARD_TRACE')
                if not trace_path:
                    raise ValueError('Managed P3 requires a private trace file')
                self._managed_trace = ManagedRunTrace(Path(trace_path))
                battle.auto_op._managed_handoff = getattr(self.ctx.run_context, 'input_handoff', None)
                battle._managed_scope_owner = self
                battle._managed_trace = self._managed_trace
                battle._managed_run_context = self.ctx.run_context
                battle._managed_handoff = battle.auto_op._managed_handoff
                battle._managed_launch_enabled = True
        except Exception:
            # 捕获异常，显式返回 Fail，防止框架自动重试
            if self._managed_requested:
                if self._managed_trace is not None:
                    self._managed_trace.close()
                    self._managed_trace = None
                log.warning('Managed P3 admission refused: selection or scope validation failed')
                return self.round_fail(status='Managed P3 refused: selection or scope validation failed')
            return self.round_fail(status='加载指令失败')

        self.ctx.dispatch_event(
            AutoBattleApp.EVENT_OP_LOADED,
            self.ctx.auto_battle_context.auto_op,
        )
        try:
            self._managed_starting = self._managed_requested
            battle.start_auto_battle()
        except Exception:
            if self._managed_requested:
                if not battle.auto_op.is_running and getattr(battle, '_managed_run_state', None) is None:
                    battle._managed_launch_enabled = False
                    if self._managed_trace is not None:
                        self._managed_trace.close()
                        self._managed_trace = None
                log.warning('Managed P3 admission refused: launch failed')
                return self.round_fail(status='Managed P3 refused: launch failed')
            raise
        finally:
            self._managed_starting = False
        if self._managed_requested:
            op = battle.auto_op
            if not op.is_running or getattr(op, '_managed_stop_token', None) is not op._input_token:
                if getattr(battle, '_managed_run_state', None) is None:
                    battle._managed_launch_enabled = False
                    if self._managed_trace is not None:
                        self._managed_trace.close()
                        self._managed_trace = None
                log.warning('Managed P3 admission refused: launch was not committed')
                return self.round_fail(status='Managed P3 refused: launch was not committed')
            self._managed_started = True
            log.info('Managed P3 admission enabled')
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
            if not self._managed_requested or self._managed_started or self._managed_starting:
                self.ctx.auto_battle_context.stop_auto_battle()
        finally:
            self._end_chain_capture('paused')

    def handle_resume(self, e=None):
        if self.current_node.node is not None and self.current_node.node.cn == '画面识别':
            battle = self.ctx.auto_battle_context
            if self._managed_requested:
                if getattr(battle, '_managed_run_state', None) is not None or not battle.input_admission.can_start():
                    log.warning('Managed P3 resume refused: the previous run has not retired')
                    return
                try:
                    self._managed_trace = ManagedRunTrace(Path(os.environ['OD_REMIELLE_GUARD_TRACE']))
                    battle._managed_trace = self._managed_trace
                except Exception:
                    log.warning('Managed P3 resume refused: trace unavailable')
                    return
            battle.resume_auto_battle()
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
            self._managed_finished = True
            if not self._managed_requested or self._managed_started or self._managed_starting:
                self.ctx.auto_battle_context.stop_auto_battle()
        finally:
            battle = self.ctx.auto_battle_context
            with battle._lifecycle_lock:
                if (self._managed_requested and getattr(battle, '_managed_scope_owner', None) is self
                        and getattr(battle, '_managed_run_state', None) is None):
                    battle._managed_launch_enabled = False
                    battle._managed_scope_owner = None
                    trace, self._managed_trace = self._managed_trace, None
                else:
                    trace = None
            if trace is not None:
                trace.close()
            self._end_chain_capture('session_ended')
            ZApplication.after_operation_done(self, result)
