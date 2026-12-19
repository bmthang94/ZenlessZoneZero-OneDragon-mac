from __future__ import annotations

import os
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, nullcontext, suppress
from dataclasses import astuple
from functools import partial
from typing import TYPE_CHECKING
from uuid import uuid4

import cv2
import numpy as np
from cv2.typing import MatLike

from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.controller.macos_vhid import MouseCursorTrace, observe_mouse_input
from one_dragon.base.debug.debug_trace_bus import TimelineTraceItem
from one_dragon.base.matcher.match_result import MatchResult
from one_dragon.base.operation.guarded_trace_evidence import commit_ack
from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputRejected,
    RunInputRevoked,
    RunInputToken,
    bind_cleanup_noop_device,
    bind_run_cleanup,
    bind_run_input,
)
from one_dragon.base.operation.run_input_monitor import RunInputMonitor
from one_dragon.base.screen import screen_utils
from one_dragon.base.screen.screen_area import ScreenArea
from one_dragon.base.screen.screen_utils import FindAreaResultEnum
from one_dragon.utils import cal_utils, cv2_utils, gpu_executor, str_utils, thread_utils
from one_dragon.utils.i18_utils import gt
from one_dragon.utils.log_utils import log
from zzz_od.auto_battle.atomic_op.atomic_op_factory import AtomicOpFactory
from zzz_od.auto_battle.auto_battle_agent_context import (
    AgentCheckResult,
    AutoBattleAgentContext,
    FrontReadiness,
)
from zzz_od.auto_battle.auto_battle_custom_context import AutoBattleCustomContext
from zzz_od.auto_battle.auto_battle_dodge_context import AutoBattleDodgeContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum
from zzz_od.auto_battle.auto_battle_state_record_service import (
    AutoBattleStateRecordService,
)
from zzz_od.auto_battle.auto_battle_target_context import AutoBattleTargetContext
from zzz_od.auto_battle.managed_run_trace import ManagedRunIdentity, ManagedRunState
from zzz_od.auto_battle.playcover_chain_capture import ChainFrameCapture
from zzz_od.auto_battle.playcover_prompts import (
    MISSED_CHAIN_HUD_MAX_AGE,
    PROMPT_CONFIRM_SECONDS,
    PROMPT_MAX_AGE,
    AssistHudRefresh,
    ChainRecoveryTrace,
    PlayCoverCaptureTiming,
    PlayCoverPrompts,
    PromptAction,
    PromptExpired,
    PromptSample,
    PromptTiming,
    playcover_chain_time_available,
    recognize_playcover_assist,
    recognize_playcover_chain,
    targeted_assist_states,
)
from zzz_od.controller.button_dispatch import (
    check_dispatch,
    current_input_trace_id,
    playcover_trace_enabled,
    trace_playcover,
)
from zzz_od.game_data.agent import Agent, AgentEnum

if TYPE_CHECKING:
    from collections.abc import Callable

    from one_dragon.base.geometry.rectangle import Rect
    from zzz_od.auto_battle.playcover_prompts import PromptTarget
    from zzz_od.context.zzz_context import ZContext


_battle_state_check_executor = ThreadPoolExecutor(thread_name_prefix='od_battle_state_check', max_workers=16)
_managed_cleanup_executor = ThreadPoolExecutor(thread_name_prefix='od_managed_cleanup', max_workers=4)

BTN_BAN_CHECK_INTERVAL: float = 0.02  # 按键禁用的识别间隔秒


class _BattleRecords(AutoBattleStateRecordService):
    """Serialize detector publication with resetting and launching a battle."""

    def __init__(self) -> None:
        super().__init__()
        self.session_lock = threading.RLock()
        self.started_at: float = 0
        self._front_time: float = 0
        self.last_touch_at: float = -1

    def batch_update_states(self, state_records: list[StateRecord]) -> None:
        # Scripted flags can be backdated and interrupted by a detector event.
        if all(record.state_name.startswith('自定义-') for record in state_records):
            super().batch_update_states(state_records)
            return
        with self.session_lock:
            # A frame captured before the reset can finish processing afterwards.
            for record in state_records:
                if 0 < record.trigger_time < self.started_at:
                    return
                if isinstance(record, FrontReadiness):
                    # Discard delayed team batches as a unit, including their front.
                    if record.trigger_time < self._front_time or record.trigger_time <= self.last_touch_at:
                        # Keep input events completed after this frame.
                        state_records = [r for r in state_records if r.trigger_time > record.trigger_time]
                        break
                    self._front_time = record.trigger_time
            super().batch_update_states(state_records)

    def latest_trace_record(self, state_name: str, *, include_untimed_clear: bool = False) -> StateRecord | None:
        """Read the most recent publication, including explicit clears."""
        with self._write_lock:
            entry = self._last_records.get(state_name)
            if entry is None:
                return None
            record = entry[0]
            if record.trigger_time < self.started_at and not (
                include_untimed_clear and record.is_clear and record.trigger_time == 0
            ):
                return None
            return record

    def trace_velina_observation(self, version: int | None, matched_at: float) -> dict[str, object]:
        """Read only the detector publication bracketed by the matching calls."""
        names = {'front': '前台-维琳娜', 'windbloom': '维琳娜-风华', 'special': '维琳娜-特殊技可用'}
        recorders = {key: self.get_state_recorder(name) for key, name in names.items()}
        with self._write_lock:
            if (not version or version != self._observation_version or self._publishing or self._incomplete):
                return {'status': 'unverified', 'reason': 'observation_changed_or_unavailable'}
            states = {}
            for key, name in names.items():
                entry = self._last_records.get(name)
                recorder = recorders[key]
                if entry is None or recorder is None:
                    continue
                record, write_version = entry
                captured_at = record.trigger_time
                # Completion increments the version after the batch's writes.
                if (write_version != version - 1 or captured_at != self._front_time
                        or captured_at <= 0 or captured_at < self.started_at):
                    continue
                if record.is_clear:
                    if key != 'special' or recorder.last_record_time > 0:
                        continue
                    value = False
                else:
                    if recorder.last_record_time != captured_at:
                        continue
                    value = 'velina' if key == 'front' else True if key == 'special' else recorder.last_value
                states[key] = {
                    'value': value, 'captured_at': captured_at, 'age_ms': round((matched_at - captured_at) * 1000),
                }
            return {
                'status': 'verified' if len(states) == len(names) else 'partial',
                'version': version, 'states': states,
            }


def _cleanup(*actions: Callable[[], None]) -> None:
    """Attempt each cleanup once and report every failure in order."""
    errors: list[Exception] = []
    for action in actions:
        try:
            action()
        except Exception as exc:
            errors.append(exc)
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise ExceptionGroup('Auto Battle cleanup failed', errors)


class AutoBattleContext:

    def __init__(self, ctx: ZContext):
        self.ctx: ZContext = ctx
        self.agent_context: AutoBattleAgentContext = AutoBattleAgentContext(self.ctx)
        self.dodge_context: AutoBattleDodgeContext = AutoBattleDodgeContext(self.ctx)
        self.custom_context: AutoBattleCustomContext = AutoBattleCustomContext(self.ctx)
        self.target_context: AutoBattleTargetContext = AutoBattleTargetContext(self.ctx)
        self.atomic_op_factory: AtomicOpFactory = AtomicOpFactory(self)
        self.state_record_service: _BattleRecords = _BattleRecords()
        self.input_admission: RunInputAdmission = RunInputAdmission()

        self._lifecycle_lock = threading.Lock()
        self._stop_generation: int = 0
        self._stopping: bool = False
        self._last_cleanup_token: RunInputToken | None = None
        self._released_inputs: set[Callable[..., None]] = set()
        self.auto_op: AutoBattleOperator | None = None
        self._op_cache: dict[str, AutoBattleOperator] = {}  # 缓存自动战斗配置
        self._verified_selection: tuple[
            str, Callable[[AutoBattleContext, bool], AutoBattleOperator]
        ] | None = None

        # 识别区域
        self._check_distance_area: ScreenArea | None = None

        # 识别锁 保证每种类型只有1实例在进行识别
        self._check_chain_lock = threading.Lock()
        self._check_quick_lock = threading.Lock()
        self._check_switch_backup_lock = threading.Lock()
        self._check_end_lock = threading.Lock()
        self._check_distance_lock = threading.Lock()

        # 识别间隔
        self._check_chain_interval: float | list[float] = 0
        self._check_quick_interval: float | list[float] = 0
        self._check_switch_backup_interval: float | list[float] = 1
        self._check_end_interval: float | list[float] = 5
        self._check_distance_interval: float | list[float] = 5

        # 上一次识别的时间
        self._last_check_chain_time: float = 0
        self._last_check_quick_time: float = 0
        self._last_check_switch_backup_time: float = 0
        self._last_check_end_time: float = 0
        self._last_check_distance_time: float = 0
        self._last_chain_front_correction_time: float = 0  # 上一次连携前台角色修正的时间
        self._playcover_prompts = PlayCoverPrompts()
        self._playcover_capture_frames: deque[PlayCoverCaptureTiming] = deque(maxlen=8)
        self._chain_frame_capture: ChainFrameCapture | None = None
        self._last_chain_capture_trace_at: float = 0
        self._last_assist_capture_trace_at: float = 0

        # 识别结果
        self.last_check_in_battle: bool = False  # 是否在战斗画面
        self.last_check_end_result: str | None = None  # 最后一次识别的结束结果
        self.last_check_distance: float = -1  # 最后一次识别的距离
        self.without_distance_times: int = 0  # 没有显示距离的次数
        self.with_distance_times: int = 0  # 有显示距离的次数

        # 自动释放终结技开关
        self.auto_ultimate_enabled: bool = True  # 是否在终结技可用时自动释放

        # 按键禁用状态的首次识别时间 禁用期间不刷新 用于判断已经禁用了多久
        self._btn_ban_first_time: dict[str, float] = {}
        self._last_btn_ban_time: float = 0
        self._last_btn_ban_result: dict[str, bool] = {}

    def _check_selection_idle(self, name: str) -> None:
        for operator in (self.auto_op, self._op_cache.get(f'auto_battle-{name}')):
            if operator is not None and (
                operator.is_running or operator.running_executor_cnt.get() > 0
            ):
                raise ValueError('Stop Auto Battle before selecting a saved preset.')

    def prepare_verified_selection(
        self, name: str, load: Callable[[AutoBattleContext, bool], AutoBattleOperator], *, guarded_p3: bool = False,
    ) -> None:
        """Recheck the editor selection on the next matching Auto Battle load."""
        self._check_selection_idle(name)
        self._verified_selection = (name, load)
        self._verified_guarded_selection: tuple[tuple[str, Callable[[AutoBattleContext, bool], AutoBattleOperator]], str] | None = (
            (self._verified_selection, uuid4().hex) if guarded_p3 else None
        )

    def init_auto_op(
        self,
        op_name: str,
        sub_dir: str = 'auto_battle'
    ) -> None:
        """
        加载自动战斗指令

        Args:
            sub_dir: 子文件夹
            op_name: 模板名称
        """
        configuration = self.input_admission.reserve_configuration()
        if configuration is None:
            raise RuntimeError('Cannot replace the operator while an input run is active or draining')
        try:
            self._load_auto_op(op_name, sub_dir)
        finally:
            configuration.release()

    def _load_auto_op(self, op_name: str, sub_dir: str) -> None:
        key = f'{sub_dir}-{op_name}'
        read_from_merged = self.ctx.battle_assistant_config.use_merged_file
        pending = self._verified_selection
        load = (
            pending[1] if pending and sub_dir == 'auto_battle' and pending[0] == op_name
            else None
        )
        if load is not None:
            self._check_selection_idle(op_name)
        self.auto_op = None

        cached = self._op_cache.get(key) if read_from_merged else None
        if load is not None:
            cached = load(self, read_from_merged)
            previous = self._op_cache.pop(key, None)
            if previous is not None:
                previous.dispose()
            if read_from_merged:
                self._op_cache[key] = cached
            self._verified_selection = None
            self._loaded_verified_selection: tuple[str, Callable[[AutoBattleContext, bool], AutoBattleOperator]] | None = pending
        elif cached is None:
            candidate = AutoBattleOperator(
                ctx=self,
                sub_dir=sub_dir,
                template_name=op_name,
                read_from_merged=read_from_merged,
            )
            # A missing preset can be published later. Cache only the resolved name.
            key = f'{sub_dir}-{candidate.get_template_name()}'
            cached = self._op_cache.get(key) if read_from_merged else None
            if cached is None:
                success, msg = candidate.init_before_running()
                if not success:
                    raise Exception(msg)
                cached = candidate
                if read_from_merged:
                    self._op_cache[key] = cached
        self.auto_op = cached

        # 识别间隔
        self._check_chain_interval = self.auto_op.check_chain_interval
        self._check_quick_interval = self.auto_op.check_quick_interval
        self._check_switch_backup_interval = 1
        self._check_end_interval = self.auto_op.check_end_interval
        self._check_distance_interval = 5

        # 初始化其它相关内容
        self.agent_context.init_auto_op(auto_op=self.auto_op)
        self.dodge_context.init_auto_op(auto_op=self.auto_op)
        self.target_context.init_auto_op(auto_op=self.auto_op)

    def start_auto_battle(self) -> None:
        self._launch_auto_battle(resume=False)

    def resume_auto_battle(self) -> None:
        self._launch_auto_battle(resume=True)

    def _launch_auto_battle(self, *, resume: bool) -> None:
        if getattr(self, '_managed_launch_enabled', False):
            self._launch_managed_auto_battle(resume=resume)
            return
        # Take the generation before waiting behind another reset. A stop
        # also cancels launch requests that have not acquired the session lock.
        with self._lifecycle_lock:
            op = self.auto_op
            if op is None or op.is_running or self._stopping or not self.input_admission.can_start():
                return
            generation = self._stop_generation

        service = self.state_record_service
        with service.session_lock:
            if generation != self._stop_generation or op is not self.auto_op or op.is_running:
                return
            if not resume:
                self.auto_ultimate_enabled = True
                self.init_battle_context()
            service.started_at = time.time()
            self._playcover_prompts = PlayCoverPrompts()
            self._playcover_capture_frames.clear()
            self._last_chain_capture_trace_at = 0
            self._last_assist_capture_trace_at = 0
            self.clear_all_states()
            with self._lifecycle_lock:
                if generation != self._stop_generation or op is not self.auto_op:
                    return
                self._released_inputs.clear()
                started = op.start_running_async(started_at=service.started_at)

        # Audio starts outside the record lock. A complete stop and a later
        # restart can both occur here, so is_running alone is insufficient.
        if started:
            with self._lifecycle_lock:
                if generation == self._stop_generation and op is self.auto_op and op.is_running:
                    self.start_context_async()

    def _launch_managed_auto_battle(self, *, resume: bool) -> None:
        with self._lifecycle_lock:
            prior_op = self.auto_op
            prior_token = getattr(prior_op, '_managed_stop_token', None)
            prior_controller = getattr(prior_op, '_managed_run_controller', None)
            controller = self.ctx.controller
            if prior_token is not None and (prior_op.is_running or prior_controller is not controller):
                return
        if prior_token is not None:
            if not self.input_admission.can_retire_run(prior_token):
                return
            try:
                if not controller.detach_run_input(self.input_admission, prior_token, pending=False):
                    return
            except RunInputRejected:
                return
        service = self.state_record_service
        with service.session_lock:
            with self._lifecycle_lock:
                op = self.auto_op
                controller = self.ctx.controller
                if op is None or op.is_running or self._stopping or not self.input_admission.can_start():
                    return
                token = self.input_admission.reserve_launch()
                if token is None:
                    return
                generation = self._stop_generation
                pending = (op, controller, token, generation)
                self._pending_managed_launch = pending
            try:
                if not resume:
                    self.auto_ultimate_enabled = True
                    self.init_battle_context()
                service.started_at = time.time()
                self._playcover_prompts = PlayCoverPrompts()
                self._playcover_capture_frames.clear()
                self._last_chain_capture_trace_at = 0
                self._last_assist_capture_trace_at = 0
                self.clear_all_states()
                started_at = service.started_at
            except BaseException:
                with self._lifecycle_lock:
                    if getattr(self, '_pending_managed_launch', None) is pending:
                        self._pending_managed_launch = None
                self.input_admission.abort_launch(token)
                raise

        registered = False
        opened = False
        started = False
        run_state: ManagedRunState | None = None
        monitor: RunInputMonitor | None = None
        channel = None
        try:
            controller.register_run_input(self.input_admission, token)
            registered = True
            scope_owner = getattr(self, '_managed_scope_owner', None)
            trace = getattr(self, '_managed_trace', None)
            request = getattr(scope_owner, '_managed_start_request', None)
            if os.environ.get('OD_REMIELLE_GUARDED_RUN') is not None and request is None:
                raise RunInputRejected('Managed Start permission is unavailable')
            if request is not None:
                channel = getattr(request, 'channel', None)
                if (channel is None or request.permit.pid != os.getpid()
                        or getattr(request, 'channel_identity', None) != (request.permit.pid, request.permit.session)
                        or not self.input_admission.bind_input_channel(
                            token, channel, startup_deadline_ns=request.permit.deadline_ns,
                            hard_deadline_ns=request.permit.hard_deadline_ns,
                            cancel_path=request.permit.directory / 'cancelled', stop_latch=request.stopped)):
                    raise RunInputRejected('Managed input channel is unavailable')

                def channel_closed() -> None:
                    self.input_admission.fence(token)
                    request.stopped.set()
                    op._stop_event.set()
                    op._run_stop.set()
                    with self._lifecycle_lock:
                        if getattr(self, '_pending_managed_launch', None) is pending:
                            self._pending_managed_launch = None
                            self._stop_generation += 1
                            return
                        valid = (self.auto_op is op and getattr(op, '_input_token', None) is token
                                 and getattr(op, '_managed_run_controller', None) is controller)
                    if valid:
                        self._stop_managed_operator(op, token)
                        context = getattr(self, '_managed_run_context', None)
                        if context is not None and context is self.ctx.run_context:
                            context.stop_running()

                monitor = RunInputMonitor(channel, channel_closed)
                monitor.start()
                request.channel_owned = True
                if not monitor.ready.result(timeout=1):
                    raise RunInputRejected('Managed input monitor is unavailable')
                if channel.send(b'S') != 1:
                    raise RunInputRejected('Managed Start was not admitted')
            if scope_owner is not None:
                run_context = getattr(self, '_managed_run_context', None)
                if (trace is None or run_context is not self.ctx.run_context
                        or getattr(run_context, 'input_handoff', None) is not None):
                    raise RunInputRejected('The managed application scope changed')
                permit_session = request.permit.session if request is not None else None
                run_state = ManagedRunState(ManagedRunIdentity.create(token.generation, started_at, permit_session), token,
                                            op, controller, run_context, scope_owner, trace, Future(),
                                            request.software_stop if request is not None else None)
                if request is not None:
                    monitor.expect_commit_ack(commit_ack(astuple(run_state.identity)), request.permit.deadline_ns)
            if request is not None:
                request.check()
                request.permit.commit()
            with service.session_lock, self._lifecycle_lock:
                if (getattr(self, '_pending_managed_launch', None) is not pending
                        or generation != self._stop_generation or op is not self.auto_op
                        or controller is not self.ctx.controller or self._stopping
                        or (run_state is not None and (getattr(self, '_managed_scope_owner', None) is not scope_owner
                            or self.ctx.run_context is not run_state.run_context
                            or getattr(run_state.run_context, 'input_handoff', None) is not None))
                        or service.started_at != started_at):
                    return
                with request.lock if request is not None else nullcontext():
                    if request is not None:
                        request.check_final_start()
                    if not self.input_admission.open_launch(token):
                        return
                    opened = True
                    self._pending_managed_launch = None
                    self._released_inputs.clear()
                    op._managed_stop_token = token
                    op._managed_run_controller = controller
                    op._input_token = token
                    if run_state is not None:
                        self._managed_run_state = run_state
                        self._managed_input_monitor = (token, monitor, channel)
                    if request is not None:
                        def stop_exact_owner() -> None:
                            self.input_admission.fence(token)
                            op._stop_event.set()
                            op._run_stop.set()
                            _managed_cleanup_executor.submit(self._stop_managed_operator, op, token)
                        request.owner_stop = stop_exact_owner
                        op._managed_start_request = request
                started = op.start_running_async(started_at=started_at, managed_token=token)
        finally:
            if not started:
                if run_state is not None and not run_state.start_written.done():
                    run_state.start_written.set_result(False)
                with self._lifecycle_lock:
                    if getattr(self, '_pending_managed_launch', None) is pending:
                        self._pending_managed_launch = None
                    if getattr(op, '_managed_stop_token', None) is token:
                        op._managed_stop_token = None
                    if run_state is not None and getattr(self, '_managed_run_state', None) is run_state:
                        self._managed_run_state = None
                    if opened:
                        self._last_cleanup_token = token
                if opened:
                    cleanup = self.input_admission.close(token)
                    if cleanup is not None:
                        cleanup.finish()
                if registered:
                    if not opened or self.input_admission.can_retire_run(token):
                        controller.detach_run_input(self.input_admission, token, pending=not opened)
                    else:
                        idle = self.input_admission.wait_closed_idle(
                            token, lambda callback: _managed_cleanup_executor.submit(callback),
                        )

                        def retire_aborted_run(done: Future[bool]) -> None:
                            try:
                                if done.result():
                                    controller.detach_run_input(self.input_admission, token, pending=False)
                            except Exception:
                                self.input_admission.record_failure(token)

                        idle.add_done_callback(retire_aborted_run)
                        self._managed_abort_future = idle
                monitor_settled = True
                if monitor is not None:
                    monitor.stop()
                    try:
                        monitor.done.result(timeout=1)
                    except Exception:
                        monitor_settled = monitor.done.done()
                if channel is not None and monitor_settled:
                    channel.close()
                if not opened and monitor_settled:
                    self.input_admission.abort_launch(token)
                if opened and channel is not None and (not monitor_settled
                        or not self.input_admission.unbind_input_channel(token)):
                    self.input_admission.quarantine(token)

        if started and run_state is not None:
            try:
                if request is not None:
                    request.check_final_start()
                run_state.trace.write('start', run_state.identity, handoff='absent', committed_ns=time.monotonic_ns())
                if request is not None and not request.stopped.is_set():
                    request.check_final_start()
                    if not self.input_admission.commit_input_channel(token, monitor.commit_ack):
                        if not request.stopped.is_set():
                            raise RunInputRejected('Exact managed Start commit could not be published')
            except Exception:
                run_state.start_written.set_result(False)
                self.input_admission.record_failure(token)
                self.stop_auto_battle()
                raise
            else:
                run_state.start_written.set_result(True)

        if started:
            with self._lifecycle_lock:
                if generation == self._stop_generation and op is self.auto_op and op.is_running:
                    self.start_context_async()

    def clear_all_states(self) -> None:
        """
        清空所有之前检测到的状态
        """
        # 获取当前策略实际使用的状态ID，而不是所有可能的状态
        if self.auto_op is None:
            return
        usage_states = self.auto_op.usage_states

        # 禁用状态重新计时 避免状态被重置后仍按旧时间判断
        self._btn_ban_first_time = {}

        # 遍历所有当前策略使用的状态，并将其重置为初始状态
        log.info(gt('正在清空 {len} 个状态...', model='log').format(len=len(usage_states)))
        for state_id in usage_states:
            recorder = self.state_record_service.get_state_recorder(state_id)
            if recorder is not None:
                recorder.reset_to_initial()
        log.info(gt('所有状态已重置为初始值。', model='log'))

    def stop_auto_battle(self) -> None:
        """
        停止自动战斗
        Returns:
            None
        """
        self._stop_auto_battle(None, None)

    def _stop_managed_operator(self, operator: AutoBattleOperator, token: RunInputToken) -> None:
        self._stop_auto_battle(operator, token)

    def _observe_managed_stop(
        self, state: ManagedRunState, stop_id: str, generation: int, requested_ns: int,
    ) -> None:
        written: Future[bool] = Future()
        self._managed_stop_written = written
        self._managed_proof_deadline = requested_ns / 1_000_000_000 + 3

        def write_stop() -> None:
            try:
                if not state.start_written.result():
                    raise RuntimeError('The start record failed')
                state.trace.write('stop_issued', state.identity, stop_id=stop_id,
                                  stop_generation=generation, requested_ns=requested_ns)
            except Exception:
                self.input_admission.record_failure(state.token)
                written.set_result(False)
            else:
                written.set_result(True)

        def schedule(_: Future[bool]) -> None:
            try:
                _managed_cleanup_executor.submit(write_stop)
            except Exception:
                self.input_admission.record_failure(state.token)
                written.set_result(False)

        state.start_written.add_done_callback(schedule)

    def _wait_for_managed_drain(
        self, state: ManagedRunState, stop_id: str, generation: int, error: BaseException | None,
    ) -> None:
        token = state.token
        proof_deadline = self._managed_proof_deadline
        terminal: Future[bool] = Future()
        self._managed_drain_future = terminal
        written = self._managed_stop_written
        idle = self.input_admission.wait_closed_idle(
            token, lambda callback: _managed_cleanup_executor.submit(callback),
        )
        scheduling_lock = threading.Lock()
        scheduled = False

        def finish() -> None:
            success = False
            committed = False
            admission_publication = None
            controller_publication = None

            def finish_publication() -> str | None:
                issue = None
                if controller_publication is not None:
                    try:
                        result = state.controller.end_run_input_publication(controller_publication)
                        if result not in ('released', 'shutdown'):
                            raise RunInputRejected('Controller publication capability is stale')
                        if result == 'shutdown':
                            issue = 'controller_shutdown'
                    except Exception:
                        issue = 'controller_handoff_failed'
                    if issue is not None:
                        self.input_admission.quarantine(token)
                        with suppress(Exception):
                            state.controller.quarantine_run_input_publication(controller_publication)
                        if issue == 'controller_handoff_failed':
                            with suppress(Exception):
                                state.controller._settle_run_input_publication(controller_publication)
                if admission_publication is not None:
                    try:
                        if not self.input_admission.end_publication(admission_publication):
                            raise RunInputRejected('Admission publication capability is stale')
                    except Exception:
                        self.input_admission.quarantine(token)
                        if controller_publication is not None:
                            with suppress(Exception):
                                state.controller.quarantine_run_input_publication(controller_publication)
                        issue = 'admission_handoff_failed' if issue is None else 'multiple_handoff_failures'
                return issue

            try:
                if error is not None or not idle.result() or not written.result():
                    raise RunInputRejected('Managed cleanup did not drain')
                with self._lifecycle_lock:
                    valid = (self._managed_run_state is state and self.auto_op is state.operator
                             and self._stop_generation == generation and not self._stopping
                             and self.ctx.controller is state.controller and self.ctx.run_context is state.run_context
                             and getattr(state.run_context, 'input_handoff', None) is None
                             and getattr(self, '_managed_scope_owner', None) is state.scope_owner
                             and state.identity.pid == os.getpid()
                             and self.state_record_service.started_at == state.identity.session_started
                             and getattr(state.operator, '_input_token', None) is token)
                if not valid or not self.input_admission.begin_retirement(token):
                    raise RunInputRejected('Managed run identity changed')
                channel_binding = getattr(self, '_managed_input_monitor', None)
                if channel_binding is not None and channel_binding[0] is token:
                    _, run_monitor, run_channel = channel_binding
                    run_monitor.stop()
                    run_monitor.done.result(timeout=1)
                    run_channel.close()
                helper = state.controller.managed_run_helper(self.input_admission, token)
                release_evidence = self.input_admission.release_evidence(token, helper)
                if not state.controller.detach_run_input(self.input_admission, token, pending=False,
                                                         retain_gate=True, expected_helper=helper):
                    raise RunInputRejected('Managed controller could not be retired')
                if state.controller.managed_run_helper(self.input_admission, token) is not helper:
                    raise RunInputRejected('The managed helper changed during retirement')
                if not state.controller.finish_run_input_retirement(self.input_admission, token, helper):
                    raise RunInputRejected('Managed controller retirement could not finish')
                if channel_binding is not None and channel_binding[0] is token:
                    if not self.input_admission.unbind_input_channel(token):
                        raise RunInputRejected('Managed input channel could not retire')
                    self._managed_input_monitor = None
                admission_publication = self.input_admission.prepare_publication(token)
                if not admission_publication:
                    raise RunInputRejected('Managed admission publication gate could not be claimed')
                controller_publication = state.controller.prepare_run_input_publication(self.input_admission, token)
                if not controller_publication:
                    raise RunInputRejected('Managed controller publication gate could not be claimed')
                if not state.controller.release_run_input_retirement(self.input_admission, token):
                    raise RunInputRejected('Managed controller retirement gate changed')
                if not self.input_admission.end_retirement(token):
                    raise RunInputRejected('Managed admission retirement reservation changed')
                with self._lifecycle_lock:
                    valid = (self._managed_run_state is state and self.auto_op is state.operator
                             and self._stop_generation == generation and not self._stopping
                             and self.ctx.controller is state.controller and self.ctx.run_context is state.run_context
                             and getattr(state.run_context, 'input_handoff', None) is None
                             and getattr(self, '_managed_scope_owner', None) is state.scope_owner
                             and state.identity.pid == os.getpid()
                             and self.state_record_service.started_at == state.identity.session_started
                             and getattr(state.operator, '_input_token', None) is token)
                if not valid:
                    raise RunInputRejected('Managed run changed during retirement')
                if not self.input_admission.publication_valid(admission_publication, token):
                    raise RunInputRejected('Managed admission changed before publication')
                if not state.controller.run_input_publication_valid(controller_publication, helper):
                    raise RunInputRejected('Managed controller changed before publication')
                # Both gates prevent new input until the completed record is written.
                # Every operation that can reject retirement has already succeeded.
                self.input_admission.begin_finalization(token)
                state.controller.begin_run_input_finalization(controller_publication)
                state.trace.write('stop_complete', state.identity, stop_id=stop_id,
                                  stop_generation=generation, handoff='absent', evidence_version=2,
                                  helper_ack=release_evidence['outcome'], releases=release_evidence,
                                  physical_neutral='unverified')
                committed = True
                success = True
                with self._lifecycle_lock:
                    self._managed_run_state = None
                    self._managed_trace = None
                    state.scope_owner._managed_trace = None
                    state.operator._managed_stop_token = None
                    if getattr(state.scope_owner, '_managed_finished', False):
                        self._managed_launch_enabled = False
                        self._managed_scope_owner = None
                close_failed = False
                try:
                    state.trace.close()
                except Exception:
                    close_failed = True
                    self.input_admission.quarantine(token)
                    with suppress(Exception):
                        state.controller.quarantine_run_input_publication(controller_publication)
                issue = finish_publication()
                if close_failed:
                    issue = 'trace_close_failed' if issue is None else 'multiple_handoff_failures'
                self._managed_handoff_failure = issue
                if issue is not None and issue != 'controller_shutdown':
                    log.error('Managed run completed, but publication handoff failed: %s', issue)
                    success = False
                if success:
                    if state.software_stop is not None:
                        state.software_stop.verify(state.controller, proof_deadline)
                    def publish_seal(seal: Callable[[], None]) -> None:
                        def checked_seal() -> None:
                            if state.software_stop is not None:
                                state.software_stop.verify_settled(state.controller, proof_deadline)
                            seal()
                        state.controller.publish_run_input_finalization(controller_publication, checked_seal)
                    state.trace.finalize(state.identity, stop_id=stop_id, generation=generation,
                                         input_commit=self.input_admission.channel_commit_evidence(token),
                                         publish=publish_seal)
                    self.input_admission.end_finalization(token)
                    state.controller.end_run_input_finalization(controller_publication)
            except Exception:
                binding = getattr(self, '_managed_input_monitor', None)
                if binding is not None and binding[0] is token:
                    _, failed_monitor, failed_channel = binding
                    failed_monitor.stop()
                    with suppress(Exception):
                        failed_monitor.done.result(timeout=1)
                    failed_channel.close()
                if not committed:
                    self.input_admission.quarantine(token)
                    if controller_publication is not None:
                        with suppress(Exception):
                            state.controller.quarantine_run_input_publication(controller_publication)
                    try:
                        if written.done() and written.result():
                            state.trace.write('stop_incomplete', state.identity, stop_id=stop_id,
                                              stop_generation=generation, reason='drain_or_identity_failed')
                    except Exception:
                        pass
                    issue = finish_publication()
                    self._managed_handoff_failure = issue or 'retirement_failed'
                    with suppress(Exception):
                        state.trace.close()
                else:
                    self.input_admission.quarantine(token)
                    if controller_publication is not None:
                        with suppress(Exception):
                            state.controller.quarantine_run_input_publication(controller_publication)
                    self._managed_handoff_failure = 'post_commit_finalization_failed'
                    with suppress(Exception):
                        finish_publication()
                    success = False
            terminal.set_result(success)

        def schedule_if_ready(_: Future[bool]) -> None:
            nonlocal scheduled
            with scheduling_lock:
                if scheduled or not idle.done() or not written.done():
                    return
                scheduled = True
            try:
                _managed_cleanup_executor.submit(finish)
            except Exception:
                self.input_admission.record_failure(token)
                terminal.set_result(False)

        idle.add_done_callback(schedule_if_ready)
        written.add_done_callback(schedule_if_ready)

    def _stop_auto_battle(
        self, expected_operator: AutoBattleOperator | None, expected_token: RunInputToken | None,
    ) -> None:
        captured = self.auto_op
        captured_token = getattr(captured, '_input_token', None)
        if expected_operator is not None and (captured is not expected_operator or captured_token is not expected_token):
            return
        if captured_token is not None and getattr(captured, '_managed_stop_token', None) is captured_token:
            self.input_admission.fence(captured_token)
            captured._stop_event.set()
            captured._run_stop.set()
            request = getattr(captured, '_managed_start_request', None)
            if request is not None:
                request.stopped.set()
        # Invalidate pending launches before releasing inputs. Release can
        # publish records and must not hold the lifecycle or session lock.
        stop_requested_ns = time.monotonic_ns()
        stop_id = uuid4().hex
        with self._lifecycle_lock:
            if self._stopping:
                return
            if expected_operator is None and getattr(self, '_pending_managed_launch', None) is not None:
                self._pending_managed_launch = None
                self._stop_generation += 1
                return
            op = self.auto_op
            token = getattr(op, '_input_token', None)
            if expected_operator is not None and (op is not expected_operator or token is not expected_token):
                return
            if token is not None and token is self._last_cleanup_token:
                return
            cleanup_lease = self.input_admission.retain_cleanup(token) if token is not None else None
            if token is not None and cleanup_lease is None:
                raise RuntimeError('Cannot clean up a superseded input run')
            self._stopping = True
            if token is not None:
                self._last_cleanup_token = token
            self._stop_generation += 1
            managed = token is not None and getattr(op, '_managed_stop_token', None) is token
            state = getattr(self, '_managed_run_state', None)
            if state is not None and (state.operator is not op or state.token is not token):
                state = None
            stop_generation = self._stop_generation
            cleanup = self.input_admission.close(token, reserve_retirement=state is not None) if managed else None
            if managed and cleanup is None:
                self._stopping = False
                if cleanup_lease is not None:
                    cleanup_lease.release(failed=True)
                return
        failed = False
        if managed:
            if state is not None:
                self._observe_managed_stop(state, stop_id, stop_generation, stop_requested_ns)

            def release_context() -> None:
                controller = getattr(op, '_managed_run_controller', None)
                if controller is not None and controller is not self.ctx.controller:
                    raise RunInputRejected('The managed controller was replaced')
                helper = controller.managed_run_helper(self.input_admission, token) if controller is not None else None
                scope = helper if helper is not None else controller
                with bind_cleanup_noop_device(scope) if scope is not None else nullcontext():
                    self.stop_context()

            outcome: Future[None] = Future()
            self._managed_cleanup_future = outcome

            def complete(error: BaseException | None) -> None:
                cleanup.finish(failed=error is not None)
                if cleanup_lease is not None:
                    cleanup_lease.release(failed=error is not None)
                with self._lifecycle_lock:
                    self._stopping = False
                if state is not None:
                    self._wait_for_managed_drain(state, stop_id, stop_generation, error)
                if error is None:
                    outcome.set_result(None)
                else:
                    outcome.set_exception(error)

            def finish_context(ticket: Future[None] | None, prior_error: BaseException | None) -> None:
                errors: list[BaseException] = []
                if prior_error is not None:
                    errors.append(prior_error)
                if ticket is not None:
                    try:
                        ticket.result()
                    except BaseException as exc:
                        errors.append(exc)
                try:
                    with bind_run_cleanup(cleanup):
                        release_context()
                except BaseException as exc:
                    errors.append(exc)
                error = errors[0] if len(errors) == 1 else BaseExceptionGroup('Auto Battle cleanup failed', errors) if errors else None
                complete(error)

            def schedule_context(ticket: Future[None]) -> None:
                try:
                    _managed_cleanup_executor.submit(finish_context, ticket, None)
                except BaseException as exc:
                    complete(exc)

            def finish_managed() -> None:
                try:
                    with bind_run_cleanup(cleanup):
                        ticket = op._stop_managed_owned(cleanup)
                except BaseException as exc:
                    finish_context(None, exc)
                    return
                if ticket is not None and not ticket.done():
                    ticket.add_done_callback(schedule_context)
                else:
                    finish_context(ticket, None)

            try:
                _managed_cleanup_executor.submit(finish_managed)
            except BaseException as exc:
                complete(exc)
                raise
            outcome.add_done_callback(thread_utils.handle_future_result)
            return
        try:
            if op is None:
                self.stop_context()
            else:
                stop_with_context = getattr(op, 'stop_running_with_context', None)
                if stop_with_context is None:
                    _cleanup(op.stop_running, self.stop_context)
                else:
                    stop_with_context(self.stop_context)
        except BaseException:
            failed = True
            raise
        finally:
            if cleanup is not None:
                cleanup.finish(failed=failed)
            if cleanup_lease is not None:
                cleanup_lease.release(failed=failed)
            with self._lifecycle_lock:
                self._stopping = False

    def init_battle_context(
            self,
    ) -> None:
        """
        初始化自动战斗上下文 在进入一个新的战斗时调用
        """
        self.agent_context.init_battle_agent_context()
        self.dodge_context.init_battle_dodge_context()

        # 上一次识别的时间
        self._last_check_chain_time: float = 0
        self._last_check_quick_time: float = 0
        self._last_check_switch_backup_time: float = 0
        self._last_check_end_time: float = 0
        self._last_check_distance_time: float = 0
        self._last_chain_front_correction_time: float = 0  # 上一次连携前台角色修正的时间

        # 识别结果
        self.last_check_end_result: str | None = None  # 识别战斗结束的结果
        self.without_distance_times: int = 0  # 没有显示距离的次数
        self.with_distance_times: int = 0  # 有显示距离的次数
        self.last_check_distance = -1

        # 新一场战斗 禁用状态重新计时
        self._btn_ban_first_time = {}

    def init_screen_area(self) -> None:
        """
        初始化识别区域 不要每次用的时候再读取
        """
        self._check_distance_area = self.ctx.screen_loader.get_area('战斗画面', '距离显示区域')

        self.area_btn_normal: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '按键-普通攻击')
        # 特殊攻击的禁用图标暂时不检测 要用时取消这行和 ban_check_list 里的注释
        # self.area_btn_special: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '按键-特殊攻击')
        self.area_btn_ultimate: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '按键-终结技')
        self.area_btn_switch: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '按键-切换角色')
        self.area_btn_switch_backup_mark: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '按键-切换后援标记')
        self.area_btn_switch_backup_gray: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '按键-切换后援灰度区域')

        self.area_chain_1: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '连携技-1')
        self.area_chain_2: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '连携技-2')

        self.agent_context.init_screen_area()

    def after_app_shutdown(self) -> None:
        """
        App关闭后进行的操作 关闭一切可能资源操作
        """
        self.stop_auto_battle()
        _battle_state_check_executor.shutdown(wait=False, cancel_futures=True)

        self.agent_context.after_app_shutdown()
        self.dodge_context.after_app_shutdown()
        self.target_context.after_app_shutdown()

    def _note_input(self, action: Callable[..., None], release: bool) -> None:
        # An interrupted hold owns its release even when the controller raises.
        if release:
            self._released_inputs.add(action)
        else:
            self._released_inputs.discard(action)

    def dodge(self, press: bool = False, press_time: float | None = None, release: bool = False) -> None:
        if press:
            e = BattleStateEnum.BTN_DODGE.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_DODGE.value + '-松开'
        else:
            e = BattleStateEnum.BTN_DODGE.value

        self._note_input(self.dodge, release)
        dispatched = self.ctx.controller.dodge(press=press, press_time=press_time, release=release)
        if dispatched is False:
            return
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))
        self._emit_debug_action(e)

    def switch_next(
        self, press: bool = False, press_time: float | None = None, release: bool = False, *,
        after_chain_target: str | None = None, after_chain_frame: float | None = None,
    ) -> bool | None:
        if after_chain_target is not None and (after_chain_frame is None or press or release):
            return False
        e = BattleStateEnum.BTN_SWITCH_NEXT.value
        if press:
            e += '-按下'
        elif release:
            e += '-松开'

        if not release:
            self._release_keys()

        self._note_input(self.switch_next, release)
        if release:
            self.ctx.controller.switch_next(press=press, press_time=press_time, release=True)
            self.state_record_service.update_state(StateRecord(e, time.time()))
        elif not self._dispatch_next(
            e, check_agent=True, press=press, press_time=press_time, after_chain_target=after_chain_target,
            after_chain_frame=after_chain_frame,
        ):
            return False if after_chain_target is not None else None
        self._emit_debug_action(e)
        return True if after_chain_target is not None else None

    def _dispatch_next(
        self, button: str, *, check_agent: bool, press: bool = False, press_time: float | None = None,
        after_chain_target: str | None = None, after_chain_frame: float | None = None,
    ) -> bool:
        team = self.agent_context.team_info
        service = self.state_record_service
        tracker = self._playcover_prompts
        session = service.started_at
        with team.update_agent_lock:
            started = time.time()
            order = team.next_agent_order()
        recovery_frame = after_chain_frame
        if after_chain_target is not None:
            if (not self.ctx.is_playcover_touch_ui or not order or order[0].agent is None
                    or order[0].agent.agent_name != after_chain_target):
                return False
            with tracker.lock:
                if (recovery_frame is None or recovery_frame != tracker.missed_chain_hud_at
                        or tracker.claimed_recovery_hud_at == recovery_frame):
                    return False
                tracker.claimed_recovery_hud_at = recovery_frame

        input_id = current_input_trace_id()
        write_attempted_at = None

        def before_traced_write() -> None:
            nonlocal write_attempted_at
            check_dispatch()
            if recovery_frame is not None:
                with ExitStack() as held:
                    for lock in (tracker.lock, team.update_agent_lock):
                        if not lock.acquire(blocking=False):
                            raise PromptExpired('recovery_observation_busy')
                        held.callback(lock.release)
                    if (recovery_frame != tracker.missed_chain_hud_at
                            or tracker.sample is None or tracker.sample.captured_at != recovery_frame
                            or recovery_frame != team.observed_at or recovery_frame <= team.last_touch_at
                            or not 0 <= time.time() - recovery_frame <= MISSED_CHAIN_HUD_MAX_AGE
                            or tracker.sample.targets or tracker.pending is not None
                            or [info.agent for info in team.next_agent_order()] != [info.agent for info in order]
                            or self._stopping or not self.last_check_in_battle
                            or tracker is not self._playcover_prompts or team is not self.agent_context.team_info
                            or session != service.started_at):
                        raise PromptExpired('recovery_observation_changed_or_expired')
                    check_dispatch()
                    # An error after this point cannot prove the click was unsent.
                    tracker.end_chain_recovery()
            write_attempted_at = time.time()

        # The submission timestamp may be absent when the helper errors after a write.
        # Keep the existing last-moment cancellation check on both paths.
        before_write = before_traced_write if input_id is not None or after_chain_target is not None else check_dispatch
        try:
            with observe_mouse_input(before_write) as submission:
                result = self.ctx.controller.switch_next(press=press, press_time=press_time, release=False)
                accepted_at = time.time()
        except PromptExpired as exc:
            if recovery_frame is None:
                raise
            if input_id is not None:
                trace_playcover('next_result', input_id=input_id, outcome='rejected', reason=str(exc))
            return False
        finally:
            if recovery_frame is not None and write_attempted_at is not None:
                with service.session_lock:
                    if tracker is self._playcover_prompts and session == service.started_at:
                        service.batch_update_states([
                            StateRecord(BattleStateEnum.PLAYCOVER_MISSED_CHAIN_NEXT_ATTEMPT.value, write_attempted_at),
                            StateRecord(BattleStateEnum.PLAYCOVER_MISSED_CHAIN_HUD.value, write_attempted_at, is_clear=True),
                        ])
        if input_id is not None:
            target = order[0].agent if order else None
            outcome = (
                'acknowledged' if result is True and submission.submitted_at is not None else
                'controller_success' if result is True else
                'write_unconfirmed' if write_attempted_at is not None else
                'rejected' if result is False else 'unknown'
            )
            trace_playcover(
                'next_result', input_id=input_id, outcome=outcome,
                requested_at=started, submitted_at=submission.submitted_at,
                write_attempted_at=write_attempted_at,
                predicted_target=target.agent_id if target is not None else None,
            )
        if result is False or (after_chain_target is not None and result is not True):
            return False
        # Keep the original attempt time for session ownership and keyboard prediction.
        cutoff = (submission.submitted_at if submission.submitted_at is not None else accepted_at) if result is True else started
        with service.session_lock:
            if team is not self.agent_context.team_info or started < service.started_at:
                if input_id is not None:
                    trace_playcover('next_state_discarded', input_id=input_id, reason='session_changed')
                return False
            records = self.agent_context.finish_next_input(
                cutoff, order, touch=result is True, check_agent=check_agent,
            )
            service.batch_update_states([StateRecord(button, time.time()), *records])
            if result is True:
                # Also reject a batch built before dispatch but published later
                # with the exact same timestamp as the touch.
                service.last_touch_at = max(service.last_touch_at, cutoff)
        return True

    def switch_prev(self, press: bool = False, press_time: float | None = None, release: bool = False):
        update_agent = False
        if press:
            e = BattleStateEnum.BTN_SWITCH_PREV.value + '-按下'
            update_agent = True
        elif release:
            e = BattleStateEnum.BTN_SWITCH_PREV.value + '-松开'
        else:
            e = BattleStateEnum.BTN_SWITCH_PREV.value
            update_agent = True

        # 切换角色前先松开所有按键，避免按键冲突（系统只能同时按下3个按键）
        if update_agent and not release:
            self._release_keys()

        # Capture the intended front before a frame can arrive during the press.
        agent_records = (
            self.agent_context.switch_prev_agent(time.time(), False, check_agent=True)
            if update_agent else []
        )
        self._note_input(self.switch_prev, release)
        self.ctx.controller.switch_prev(press=press, press_time=press_time, release=release)
        self.state_record_service.batch_update_states([StateRecord(e, time.time()), *agent_records])
        self._emit_debug_action(e)

    def switch_backup(self, press: bool = False, press_time: float | None = None, release: bool = False):
        if press:
            e = BattleStateEnum.BTN_SWITCH_BACKUP.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_SWITCH_BACKUP.value + '-松开'
        else:
            e = BattleStateEnum.BTN_SWITCH_BACKUP.value

        self._note_input(self.switch_backup, release)
        self.ctx.controller.switch_backup(press=press, press_time=press_time, release=release)
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))
        self._emit_debug_action(e)

    def normal_attack(self, press: bool = False, press_time: float | None = None, release: bool = False) -> bool | None:
        if press:
            e = BattleStateEnum.BTN_SWITCH_NORMAL_ATTACK.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_SWITCH_NORMAL_ATTACK.value + '-松开'
        else:
            e = BattleStateEnum.BTN_SWITCH_NORMAL_ATTACK.value

        self._note_input(self.normal_attack, release)
        if self.ctx.controller.normal_attack(press=press, press_time=press_time, release=release) is False:
            return False
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))
        self._emit_debug_action(e)

    def special_attack(self, press: bool = False, press_time: float | None = None, release: bool = False) -> bool | None:
        if press:
            e = BattleStateEnum.BTN_SWITCH_SPECIAL_ATTACK.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_SWITCH_SPECIAL_ATTACK.value + '-松开'
        else:
            e = BattleStateEnum.BTN_SWITCH_SPECIAL_ATTACK.value

        self._note_input(self.special_attack, release)
        if self.ctx.controller.special_attack(press=press, press_time=press_time, release=release) is False:
            return False
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))
        self._emit_debug_action(e)

    def ultimate(self, press: bool = False, press_time: float | None = None, release: bool = False):
        if press:
            e = BattleStateEnum.BTN_ULTIMATE.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_ULTIMATE.value + '-松开'
        else:
            e = BattleStateEnum.BTN_ULTIMATE.value

        self._note_input(self.ultimate, release)
        self.ctx.controller.ultimate(press=press, press_time=press_time, release=release)
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))
        self._emit_debug_action(e)

    def chain_left(self, press: bool = False, press_time: float | None = None, release: bool = False):
        update_agent = False
        if press:
            e = BattleStateEnum.BTN_CHAIN_LEFT.value + '-按下'
            update_agent = True
        elif release:
            e = BattleStateEnum.BTN_CHAIN_LEFT.value + '-松开'
        else:
            e = BattleStateEnum.BTN_CHAIN_LEFT.value
            update_agent = True

        start_time = time.time()
        self._note_input(self.chain_left, release)
        self.ctx.controller.chain_left(press=press, press_time=press_time, release=release)

        finish_time = time.time()
        state_records = [StateRecord(e, finish_time)]
        if update_agent:
            # 切换角色的状态时间应该是按键开始时间
            # 使用正确的连携技逻辑，而不是简单的切换到上一个角色
            agent_records = self.agent_context.chain_left(start_time, False)
            for i in agent_records:
                state_records.append(i)
        self.state_record_service.batch_update_states(state_records)
        self._emit_debug_action(e)

    def chain_right(self, press: bool = False, press_time: float | None = None, release: bool = False):
        update_agent = False
        if press:
            e = BattleStateEnum.BTN_CHAIN_RIGHT.value + '-按下'
            update_agent = True
        elif release:
            e = BattleStateEnum.BTN_CHAIN_RIGHT.value + '-松开'
        else:
            e = BattleStateEnum.BTN_CHAIN_RIGHT.value
            update_agent = True

        start_time = time.time()
        self._note_input(self.chain_right, release)
        self.ctx.controller.chain_right(press=press, press_time=press_time, release=release)

        finish_time = time.time()
        state_records = [StateRecord(e, finish_time)]
        if update_agent:
            # 切换角色的状态时间应该是按键开始时间
            # 使用正确的连携技逻辑，而不是简单的切换到下一个角色
            agent_records = self.agent_context.chain_right(start_time, False)
            for i in agent_records:
                state_records.append(i)
        self.state_record_service.batch_update_states(state_records)
        self._emit_debug_action(e)

    def _emit_debug_action(self, action_name: str) -> None:
        bus = self.ctx.debug_trace_bus
        if not bus.enabled:
            return
        bus.add_timeline(
            TimelineTraceItem(
                category="action",
                title="auto_battle",
                detail=str(action_name),
                level="INFO",
            )
        )

    def move_w(self, press: bool = False, press_time: float | None = None, release: bool = False):
        if press:
            e = BattleStateEnum.BTN_MOVE_W.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_MOVE_W.value + '-松开'
        else:
            e = BattleStateEnum.BTN_MOVE_W.value

        self._note_input(self.move_w, release)
        self.ctx.controller.move_w(press=press, press_time=press_time, release=release)
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))

    def move_s(self, press: bool = False, press_time: float | None = None, release: bool = False):
        if press:
            e = BattleStateEnum.BTN_MOVE_S.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_MOVE_S.value + '-松开'
        else:
            e = BattleStateEnum.BTN_MOVE_S.value

        self._note_input(self.move_s, release)
        self.ctx.controller.move_s(press=press, press_time=press_time, release=release)
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))

    def move_a(self, press: bool = False, press_time: float | None = None, release: bool = False):
        if press:
            e = BattleStateEnum.BTN_MOVE_A.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_MOVE_A.value + '-松开'
        else:
            e = BattleStateEnum.BTN_MOVE_A.value

        self._note_input(self.move_a, release)
        self.ctx.controller.move_a(press=press, press_time=press_time, release=release)
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))

    def move_d(self, press: bool = False, press_time: float | None = None, release: bool = False):
        if press:
            e = BattleStateEnum.BTN_MOVE_D.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_MOVE_D.value + '-松开'
        else:
            e = BattleStateEnum.BTN_MOVE_D.value

        self._note_input(self.move_d, release)
        self.ctx.controller.move_d(press=press, press_time=press_time, release=release)
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))

    def lock(self, press: bool = False, press_time: float | None = None, release: bool = False):
        if press:
            e = BattleStateEnum.BTN_LOCK.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_LOCK.value + '-松开'
        else:
            e = BattleStateEnum.BTN_LOCK.value

        self._note_input(self.lock, release)
        self.ctx.controller.lock(press=press, press_time=press_time, release=release)
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))

    def chain_cancel(self, press: bool = False, press_time: float | None = None, release: bool = False):
        if press:
            e = BattleStateEnum.BTN_CHAIN_CANCEL.value + '-按下'
        elif release:
            e = BattleStateEnum.BTN_CHAIN_CANCEL.value + '-松开'
        else:
            e = BattleStateEnum.BTN_CHAIN_CANCEL.value

        self._note_input(self.chain_cancel, release)
        self.ctx.controller.chain_cancel(press=press, press_time=press_time, release=release)
        finish_time = time.time()
        self.state_record_service.update_state(StateRecord(e, finish_time))

    def quick_assist(self) -> None:
        self._switch_to_position(self.agent_context.quick_assist_position(), check_agent=False)

    def targeted_prompt(self, action: PromptAction, agent_name: str) -> None:
        """Route an explicitly targeted prompt without predicting success."""
        if not getattr(self.ctx, 'is_playcover_touch_ui', False):
            service = self.state_record_service
            state = f'{action.observation_prefix}-{agent_name}'
            record = service.latest_trace_record(state)
            now = time.time()
            if (record is not None and not record.is_clear and 0 <= now - record.trigger_time <= 0.45
                    and service.is_current_event(record, {state}, now, deferred=True)):
                match action:
                    case PromptAction.ASSIST:
                        self._switch_to_position(self.agent_context.team_info.get_agent_pos_by_name(agent_name), check_agent=False)
                    case PromptAction.CHAIN_LEFT:
                        self.chain_left()
                    case PromptAction.CHAIN_RIGHT:
                        self.chain_right()
            return

        service = self.state_record_service
        tracker = self._playcover_prompts
        team = self.agent_context.team_info
        session = service.started_at
        tracing = playcover_trace_enabled()

        def team_is_fresh(now: float) -> bool:
            return team.observed_at > team.last_touch_at and 0 <= now - team.observed_at <= 0.8

        with tracker.lock:
            offer_checked_at = time.time()
            target = tracker.eligible(action, agent_name, offer_checked_at, session)
            sample = tracker.sample
        if target is None or sample is None or sample.viewport is None:
            if tracing:
                timing = PromptTiming(offer_checked_at, sample.captured_at if sample is not None else None)
                trace_playcover('prompt_rejected', action=action.value, target=agent_name,
                                phase='preflight', reason='no_fresh_offer', **timing.fields())
            return
        preflight = None
        with team.update_agent_lock:
            now = time.time()
            fresh = team_is_fresh(now)
            if tracing:
                preflight = PromptTiming(now, sample.captured_at, (team.observed_at, team.last_touch_at))
            order = team.agent_list.copy() if fresh else []
        index = next((i for i, info in enumerate(order)
                      if info.agent is not None and info.agent.agent_name == agent_name), 0)
        if not index:
            if preflight is not None:
                trace_playcover('prompt_rejected', action=action.value, target=agent_name,
                                phase='preflight', reason='target_not_in_reserve' if fresh else 'stale_team',
                                **preflight.fields())
            return

        controller = self.ctx.controller
        attempted_at = None
        guard = None
        guard_sample = None
        guard_eligible = None
        guard_consumed = None
        guard_pending = None
        reason = 'guard_not_reached'
        cursor_trace = MouseCursorTrace() if tracing else None
        viewport_checked = False
        live_viewport = None

        def prepare_write() -> None:
            nonlocal viewport_checked, live_viewport
            # Wait for observation writers before querying the active window and cursor.
            with tracker.lock, team.update_agent_lock:
                check_dispatch()
            if cursor_trace is not None:
                cursor_trace.mark('viewport_guard')
            live_viewport = controller.combat_prompt_viewport()
            viewport_checked = True
            if live_viewport != sample.viewport:
                raise PromptExpired('viewport_changed')

        def before_write() -> None:
            nonlocal attempted_at, guard, guard_sample, guard_eligible, guard_consumed, guard_pending
            # Window and cursor checks have run. Another observation writer must
            # not make the destination checks stale by blocking this commit.
            if cursor_trace is not None:
                cursor_trace.mark('observation_guard')
            with ExitStack() as held_locks:
                for lock in (tracker.lock, team.update_agent_lock):
                    if not lock.acquire(blocking=False):
                        raise PromptExpired('observation_busy')
                    held_locks.callback(lock.release)
                now = time.time()
                current = tracker.eligible(action, agent_name, now, session)
                if tracing:
                    guard_sample = tracker.sample
                    guard_eligible = current is not None
                    guard_consumed, guard_pending = tracker.consumed, tracker.pending is not None
                    guard = PromptTiming(now, tracker.sample.captured_at if tracker.sample is not None else None,
                                         (team.observed_at, team.last_touch_at))
                if (tracker is not self._playcover_prompts or session != service.started_at
                        or self._stopping or team is not self.agent_context.team_info):
                    raise PromptExpired('session_changed')
                if not team_is_fresh(now):
                    raise PromptExpired('stale_team')
                if tracker.sample is None or not tracker.sample.targets:
                    raise PromptExpired('no_current_offer')
                if (tracker.sample.viewport != sample.viewport
                        or current is None or abs(current.point.x - target.point.x) > 4
                        or abs(current.point.y - target.point.y) > 4):
                    raise PromptExpired('offer_changed_or_expired')
                if [info.agent for info in team.agent_list] != [info.agent for info in order]:
                    raise PromptExpired('lineup_changed')
                check_dispatch()
                tracker.consumed = True
                attempted_at = time.time()
                tracker.pending = agent_name, attempted_at
                if action != PromptAction.ASSIST:
                    tracker.chain_input_attempted = True

        result = False
        try:
            with observe_mouse_input(before_write, prepare=prepare_write, cursor_trace=cursor_trace) as submission:
                result = controller.click_combat_prompt(target.point)
        except PromptExpired as exc:
            reason = str(exc)
            return
        finally:
            cursor_fields = {}
            if cursor_trace is not None:
                cursor_fields = {
                    'cursor': cursor_trace.fields(),
                    'live_viewport_matches': live_viewport == sample.viewport if viewport_checked else None,
                    'expected_viewport': sample.viewport[2],
                    'live_viewport': live_viewport[2] if live_viewport is not None else None,
                }
            if attempted_at is not None:
                cutoff = submission.submitted_at or attempted_at
                with service.session_lock:
                    if tracker is self._playcover_prompts and session == service.started_at:
                        records = self.agent_context.finish_next_input(
                            cutoff, order[index:] + order[:index], touch=True, check_agent=True,
                        )
                        service.batch_update_states(records)
                        service.last_touch_at = max(service.last_touch_at, cutoff)
                if preflight is not None:
                    trace_playcover(
                        'prompt_input', action=action.value, target=agent_name,
                        captured_at=sample.captured_at, attempted_at=attempted_at,
                        submitted_at=submission.submitted_at, acknowledged=result is True,
                        offer_checked_at=offer_checked_at, preflight=preflight.fields(),
                        guard=guard.fields() if guard is not None else None,
                        **cursor_fields,
                    )
            elif preflight is not None:
                candidate = guard_sample.target(action) if guard_sample is not None else None
                phase = 'controller' if reason == 'guard_not_reached' else 'hid_guard'
                if cursor_trace is not None and cursor_trace.reason in ('cursor_mismatch', 'cursor_unreadable'):
                    phase, reason = 'cursor_guard', cursor_trace.reason
                trace_playcover(
                    'prompt_rejected', action=action.value, target=agent_name,
                    phase=phase, reason=reason,
                    captured_at=sample.captured_at, offer_checked_at=offer_checked_at,
                    preflight=preflight.fields(), guard=guard.fields() if guard is not None else None,
                    expected_point=target.point.tuple(), current_target=candidate.name if candidate is not None else None,
                    current_point=candidate.point.tuple() if candidate is not None else None,
                    observation_status=guard_sample.observation_status if guard_sample is not None else None,
                    candidate_eligible=guard_eligible, consumed=guard_consumed, pending=guard_pending,
                    viewport_matches=guard_sample.viewport == sample.viewport if guard_sample is not None else None,
                    offer_session_matches=guard_sample.session == session if guard_sample is not None else None,
                    **cursor_fields,
                )

    def playcover_prompt_pending(self, now: float) -> bool:
        tracker = self._playcover_prompts
        with tracker.lock:
            return tracker.pending is not None and now - tracker.pending[1] <= PROMPT_CONFIRM_SECONDS

    def playcover_prompt_observation_timing(self, now: float) -> PromptTiming:
        sample = self._playcover_prompts.sample
        if sample is None:
            return PromptTiming(now, None)
        return PromptTiming(now, sample.captured_at, sample.team_observation)

    def confirm_playcover_prompt(self, front: str, captured_at: float) -> None:
        result = self._playcover_prompts.confirm(front, captured_at)
        if (result is not None and result[1] == 'confirmed' and self._playcover_prompts.chain_input_attempted
                and self._chain_frame_capture is not None):
            try:
                self._chain_frame_capture.confirm(self.state_record_service.started_at, captured_at)
            except Exception:
                log.warning('Chain frame confirmation diagnostic failed', exc_info=True)
        if result is not None and playcover_trace_enabled():
            expected, outcome = result
            trace_playcover('prompt_hud', target=expected, front=front, outcome=outcome, captured_at=captured_at)

    def record_playcover_capture(self, timing: PlayCoverCaptureTiming) -> None:
        self._playcover_capture_frames.append(timing)

    def _playcover_capture_timing(self, captured_at: float) -> PlayCoverCaptureTiming | None:
        if not self._playcover_capture_frames:
            return None
        return next((frame for frame in reversed(self._playcover_capture_frames.copy())
                     if frame.captured_at == captured_at), None)

    def _refresh_playcover_assist_hud(
        self, screen: MatLike, captured_at: float, target: str, order: tuple[Agent | None, ...],
        still_current: Callable[[], bool],
    ) -> bool:
        operator = self.auto_op
        if operator is None or not still_current():
            return False
        scene = operator.trigger_2_scene.get(BattleStateEnum.STATUS_QUICK_ASSIST_READY.value)
        if scene is None or not order or any(agent is None for agent in order):
            return False
        states = targeted_assist_states(scene.handlers, target)
        if states is None:
            return False
        gauges = frozenset(
            name for entry in AgentEnum
            for name in (f'{entry.value.agent_name}-能量', *(state.state_name for state in entry.value.state_list or ()))
            if name in states
        )
        tracker = self._playcover_prompts

        def eligible() -> bool:
            if not still_current() or not 0 <= time.time() - captured_at <= PROMPT_MAX_AGE:
                return False
            with tracker.lock:
                return (tracker.pending is None
                        and not (tracker.consumed and tracker.offer == ((PromptAction.ASSIST, target),))
                        and (tracker.sample is None or tracker.sample.captured_at < captured_at))

        if not eligible():
            return False
        timing = self._playcover_capture_timing(captured_at)
        if timing is not None:
            timing.mark('assist_refresh_start_ms')
        refresh = AssistHudRefresh(tuple(agent.agent_name for agent in order), gauges, eligible)
        result = self.agent_context.check_agent_related(screen, captured_at, assist_refresh=refresh)
        if timing is not None:
            timing.mark('assist_refresh_end_ms')
            timing.fields['assist_refresh_result'] = result.name
        return (result is AgentCheckResult.OBSERVED and eligible()
                and self.agent_context.team_info.observed_at == captured_at)

    def _observe_playcover_prompts(
        self, screen: MatLike, captured_at: float, in_battle: bool, *,
        assist_check: AgentCheckResult | None = None, still_current: Callable[[], bool] | None = None,
    ) -> None:
        service = self.state_record_service
        session = service.started_at
        tracker = self._playcover_prompts
        # A recognized team's portraits constrain the target and keep a full-roster
        # template sweep out of the combat loop.
        team = self.agent_context.team_info
        tracing = playcover_trace_enabled()
        timing = self._playcover_capture_timing(captured_at) if tracing else None
        chain_trace = timing.fields if timing is not None and not in_battle else None
        stage = 'assist' if in_battle else 'chain'
        if timing is not None:
            timing.mark(f'{stage}_start_ms')
        with team.update_agent_lock:
            candidates = [(info.agent, info.matched_template_id) for info in team.agent_list if info.agent is not None]
            reserves = {info.agent.agent_name for info in team.agent_list[1:] if info.agent is not None}
            order = tuple(info.agent for info in team.agent_list) if assist_check is AgentCheckResult.INTERVAL else ()
            team_observation = (team.observed_at, team.last_touch_at) if tracing else None
            if timing is not None:
                timing.fields['team_snapshot'] = {
                    'observed_at': team.observed_at, 'last_touch_at': team.last_touch_at,
                    'order': tuple(info.agent.agent_name if info.agent else None for info in team.agent_list),
                    'predicted_front': team.predicted_front.agent_name if team.predicted_front else None,
                    'switched_at': team.switched_at,
                    'note': 'separate observation after capture; not atomic with other phases',
                }
            accepted_hud = (in_battle and assist_check is AgentCheckResult.OBSERVED
                            and team.observed_at == captured_at > team.last_touch_at
                            and len(candidates) == len(team.agent_list) == 3)
        if accepted_hud and tracker.last_chain_offer_at is not None:
            # The returning lineup and its front HUD readings must come from the same frame.
            accepted_hud = all(
                (record := service.latest_trace_record(state.state_name)) is not None
                and record.trigger_time == captured_at and record.value is not None and not record.is_clear
                for state in candidates[0][0].state_list or ()
            )
        if timing is not None:
            timing.mark(f'{stage}_team_ready_ms')
            timing.fields['team_observed_at'] = team_observation[0]
        targets = ()
        if reserves and candidates:
            if in_battle:
                if assist_check not in (AgentCheckResult.BUSY, AgentCheckResult.REJECTED):
                    targets = recognize_playcover_assist(screen, self.ctx.template_loader, candidates)
            elif playcover_chain_time_available(screen, trace=chain_trace):
                targets = recognize_playcover_chain(screen, self.ctx.template_loader, candidates, trace=chain_trace)
                if chain_trace is not None:
                    chain_trace['chain_non_reserves'] = tuple(
                        (action.name, target.name) for action, target in targets if target.name not in reserves
                    )
            targets = tuple((action, target) for action, target in targets if target.name in reserves)
        if timing is not None:
            if chain_trace is not None and (not reserves or not candidates):
                timing.fields['chain_timer_result'] = 'skipped_no_reserve_team'
            timing.fields[f'{stage}_eligible_targets'] = tuple((action.name, target.name) for action, target in targets)
            timing.mark(f'{stage}_recognized_ms')
        viewport = self.ctx.controller.combat_prompt_viewport(screen) if targets else None
        if timing is not None and not in_battle and viewport is not None:
            rect = viewport[2]
            timing.fields['chain_viewport'] = (viewport[0], viewport[1], (rect.x1, rect.y1, rect.x2, rect.y2))
        if targets and timing is not None and in_battle:
            timing.mark('assist_viewport_checked_ms')
        dispatchable = viewport is not None
        if viewport is not None and assist_check is AgentCheckResult.INTERVAL:
            dispatchable = (still_current is not None
                            and self._refresh_playcover_assist_hud(screen, captured_at, targets[0][1].name, order,
                                                                  still_current)
                            and self.ctx.controller.combat_prompt_viewport(screen) == viewport)
            if dispatchable and tracing:
                with team.update_agent_lock:
                    team_observation = (team.observed_at, team.last_touch_at)
        if timing is not None:
            timing.mark(f'{stage}_viewport_done_ms')
            if in_battle:
                timing.fields['assist_team_observed_at'] = team_observation[0]
        status = None
        if tracing:
            if dispatchable:
                status = 'recognized'
            elif viewport is not None:
                status = 'assist_hud_unavailable'
            else:
                status = 'viewport_unavailable' if targets else 'no_eligible_target'
        sample = PromptSample(
            captured_at, session, targets if viewport is not None else (), viewport, team_observation, status,
            dispatchable=dispatchable,
        )
        if (session != service.started_at or (still_current is not None and not still_current())
                or not tracker.observe(sample)):
            return
        with tracker.lock:
            offered = dict(sample.targets) if dispatchable and not tracker.consumed and tracker.pending is None else {}
        if not in_battle and offered and self._chain_frame_capture is not None:
            try:
                self._chain_frame_capture.offer(session, captured_at, tuple(
                    (action.name, target.name) for action, target in offered.items()
                ))
            except Exception:
                log.warning('Chain frame offer diagnostic failed', exc_info=True)
        observed_at = time.time() if offered and tracing else None
        if observed_at is not None:
            trace_playcover(
                'prompt_observed', captured_at=captured_at,
                targets={action.value: (target.name, target.point.tuple()) for action, target in offered.items()},
                **PromptTiming(observed_at, captured_at, team_observation).fields(),
            )
        updates = []
        for action in PromptAction:
            target = offered.get(action)
            prefix = action.observation_prefix
            for agent, _ in candidates:
                updates.append(StateRecord(
                    f'{prefix}-{agent.agent_name}', captured_at,
                    is_clear=target is None or target.name != agent.agent_name,
                ))
        updates.extend((
            StateRecord(BattleStateEnum.STATUS_CHAIN_READY.value, captured_at, is_clear=not any(
                action != PromptAction.ASSIST for action in offered
            )),
            StateRecord(
                BattleStateEnum.STATUS_QUICK_ASSIST_READY.value, captured_at,
                is_clear=PromptAction.ASSIST not in offered,
            ),
        ))
        if timing is not None:
            timing.fields[f'{stage}_observation'] = status
            timing.fields[f'{stage}_published_targets'] = tuple((action.name, target.name) for action, target in offered.items())
            if in_battle:
                timing.fields['assist_observed_at'] = observed_at
            timing.mark(f'{stage}_publish_start_ms')
        recovery = None
        with service.session_lock:
            if session != service.started_at or (still_current is not None and not still_current()):
                return
            with tracker.lock:
                if tracker.sample is not sample:
                    return
                if (accepted_hud and tracker.last_chain_offer_at is not None
                        and tracker.accept_battle_hud(captured_at, time.time(), has_assist=bool(targets))):
                    updates.append(StateRecord(BattleStateEnum.PLAYCOVER_MISSED_CHAIN_HUD.value, captured_at))
                if tracing:
                    recovery = self._note_chain_recovery(tracker, sample, offered, in_battle)
            service.batch_update_states(updates)
        if timing is not None:
            timing.mark(f'{stage}_publish_end_ms')
        if recovery is not None:
            self._trace_chain_recovery(sample, in_battle, timing, *recovery)
            if recovery[2] is not None and self._chain_frame_capture is not None:
                try:
                    self._chain_frame_capture.resumed_hud(session, captured_at)
                except Exception:
                    log.warning('Chain frame HUD diagnostic failed', exc_info=True)
        if timing is not None and offered:
            if in_battle and captured_at - self._last_assist_capture_trace_at >= 1:
                self._last_assist_capture_trace_at = captured_at
                timing.fields['assist_published_at'] = time.time()
                _battle_state_check_executor.submit(
                    trace_playcover, 'assist_capture_timing', captured_at=captured_at, capture=timing.snapshot(),
                )
            elif not in_battle and captured_at - self._last_chain_capture_trace_at >= 1:
                self._last_chain_capture_trace_at = captured_at
                frames = [frame.snapshot() for frame in self._playcover_capture_frames.copy()
                          if frame.captured_at >= session]
                _battle_state_check_executor.submit(
                    trace_playcover, 'chain_capture_timing', captured_at=captured_at, frames=frames,
                )

    def _note_chain_recovery(
        self, tracker: PlayCoverPrompts, sample: PromptSample, offered: dict[PromptAction, PromptTarget],
        in_battle: bool,
    ) -> tuple[float, bool, dict[str, object] | None] | None:
        captured_at = sample.captured_at
        recovery = tracker.chain_recovery_trace
        if any(action != PromptAction.ASSIST for action in offered):
            if recovery is None or recovery.hud_returned:
                tracker.chain_recovery_trace = ChainRecoveryTrace(captured_at)
            else:
                recovery.last_offer_at = captured_at
            return None
        if recovery is None or recovery.hud_returned:
            return None
        hud = None
        if in_battle and sample.team_observation is not None and sample.team_observation[0] == captured_at:
            hud = self.agent_context.trace_hud_fields(time.time())
            reserves = hud.get('reserves')
            if (hud.get('captured_at') != captured_at or not hud.get('front')
                    or not isinstance(reserves, tuple) or not reserves or None in reserves):
                hud = None
        cleared = not recovery.cleared
        recovery.cleared = True
        recovery.hud_returned = hud is not None
        return (recovery.last_offer_at, cleared, hud) if cleared or hud is not None else None

    def _trace_chain_recovery(
        self, sample: PromptSample, in_battle: bool, timing: PlayCoverCaptureTiming | None,
        last_offer_at: float, cleared: bool, hud: dict[str, object] | None,
    ) -> None:
        now, captured_at = time.time(), sample.captured_at
        fields = PromptTiming(now, last_offer_at, sample.team_observation).fields()
        details = timing.fields if timing is not None else {}
        if cleared:
            trace_playcover(
                'chain_offer_cleared', captured_at=captured_at, offer_expires_at=last_offer_at + PROMPT_MAX_AGE,
                expired_by_clear=now - last_offer_at > PROMPT_MAX_AGE,
                in_battle=in_battle, observation=sample.observation_status,
                timer=details.get('chain_timer_result'), cards=details.get('chain_cards_result'), **fields,
            )
        if hud is not None:
            trace_playcover(
                'chain_hud_resumed', in_battle=True,
                agent_publish_done_ms=details.get('agent_publish_done_ms'), **fields, **hud,
            )

    def _check_playcover_agent_and_assist(
        self, screen: MatLike, captured_at: float, generation: int | None = None,
    ) -> None:
        # Publish the same frame's front and gauges before an Assist can trigger.
        session = self.state_record_service.started_at
        if generation is None:
            generation = self._stop_generation
        operator = self.auto_op
        tracker = self._playcover_prompts
        team = self.agent_context.team_info
        previous = tracker.sample
        if previous is not None and captured_at <= previous.captured_at:
            return

        def still_current() -> bool:
            return (not self._stopping and generation == self._stop_generation
                    and operator is self.auto_op and tracker is self._playcover_prompts
                    and team is self.agent_context.team_info
                    and session == self.state_record_service.started_at and captured_at >= session)

        if not still_current():
            return
        timing = self._playcover_capture_timing(captured_at)
        if timing is None:
            result = self.agent_context.check_agent_related(screen, captured_at)
        else:
            result = self.agent_context.check_agent_related(screen, captured_at, timing=timing)
        if still_current():
            self._observe_playcover_prompts(screen, captured_at, in_battle=True, assist_check=result,
                                            still_current=still_current)

    def switch_by_name(self, agent_name: str) -> None:
        pos = self.agent_context.team_info.get_agent_pos_by_name(agent_name)
        self._switch_to_position(pos, check_agent=True)

    def _switch_to_position(self, pos: int, *, check_agent: bool) -> None:
        if pos == 2:
            self._dispatch_next(BattleStateEnum.BTN_SWITCH_NEXT.value, check_agent=check_agent)
        elif pos == 3:
            records = self.agent_context.switch_prev_agent(time.time(), False, check_agent=check_agent)
            self.ctx.controller.switch_prev()
            records.append(StateRecord(BattleStateEnum.BTN_SWITCH_PREV.value, time.time()))
            self.state_record_service.batch_update_states(records)

    def check_battle_state(
        self,
        screen: MatLike | None,
        screenshot_time: float,
        check_battle_end_normal_result: bool = False,
        check_battle_end_hollow_result: bool = False,
        check_battle_end_defense_result: bool = False,
        check_distance: bool = False,
        sync: bool = False
    ) -> bool:
        """
        识别战斗状态的总入口
        :return: 当前是否在战斗画面
        """
        if screen is None:
            return self.last_check_in_battle

        with self._lifecycle_lock:
            generation = self._stop_generation
            detector_operator = self.auto_op
            detector_token = getattr(detector_operator, '_input_token', None)
            detector_session = self.state_record_service.started_at
        timing = self._playcover_capture_timing(screenshot_time)
        if timing is not None:
            timing.mark('battle_check_start_ms')
        normal_attack_available: bool = self.is_normal_attack_btn_available(screen)

        # 普通攻击和终结技各自判断 按钮禁用时中心显示灰白 X 只看圆心区域 外圈进度环不参与
        # 禁用的按钮图标变了 模板匹配不到 不能当成离开战斗 否则战斗结束识别会被误触发
        ban_check_list: list[tuple[str, ScreenArea, str]] = [
            (BattleStateEnum.STATUS_NORMAL_ATTACK_BAN.value, self.area_btn_normal, 'btn_ban_normal_attack'),
            # 特殊攻击的禁用图标暂时不检测 要用时取消下面的注释
            # (BattleStateEnum.STATUS_SPECIAL_BAN.value, self.area_btn_special, 'btn_ban_special_attack'),
            (BattleStateEnum.STATUS_ULTIMATE_BAN.value, self.area_btn_ultimate, 'btn_ban_ultimate'),
        ]

        ban_result: dict[str, bool] = self.check_btn_ban(screen, ban_check_list)
        in_battle: bool = normal_attack_available or ban_result.get(BattleStateEnum.STATUS_NORMAL_ATTACK_BAN.value, False)
        was_in_battle: bool = self.last_check_in_battle

        self.last_check_in_battle = in_battle
        targeted_playcover = (
            getattr(self.ctx, 'is_playcover_touch_ui', False)
            and getattr(self.auto_op, 'has_targeted_prompts', False)
        )
        if timing is not None:
            timing.mark('battle_classified_ms')
            timing.fields.update(
                in_battle=in_battle, normal_attack_available=normal_attack_available,
                normal_attack_banned=ban_result.get(BattleStateEnum.STATUS_NORMAL_ATTACK_BAN.value, False),
                ultimate_banned=ban_result.get(BattleStateEnum.STATUS_ULTIMATE_BAN.value, False),
            )
            timing.fields['chain_route'] = 'battle_hud' if in_battle else 'selector' if targeted_playcover else 'inactive'
            if not in_battle:
                timing.fields['agent_result'] = 'outside_battle'
            elif ban_result.get(BattleStateEnum.STATUS_ULTIMATE_BAN.value, False):
                timing.fields['agent_result'] = 'ultimate_banned'
        if targeted_playcover and not in_battle:
            self._observe_playcover_prompts(screen, screenshot_time, in_battle=False)
        if not in_battle and was_in_battle:
            # 刚离开战斗画面（如进入战斗结算或连携），重置战斗结束检测冷却以便立即识别结算按钮
            self._last_check_end_time = 0
        if normal_attack_available:
            self.state_record_service.update_state(
                StateRecord(BattleStateEnum.STATUS_NORMAL_ATTACK_READY.value, screenshot_time))
        else:
            # 离开战斗(普攻按钮消失):立即清状态,不依赖默认时间窗口在战后自然失效,
            # 避免战后残留的"按键可用"让 速切模板-通用 兜底继续发普攻(#2157)
            self.state_record_service.update_state(
                StateRecord(BattleStateEnum.STATUS_NORMAL_ATTACK_READY.value, is_clear=True))

        ban_state_records = self._update_btn_ban_states(ban_result, screenshot_time)
        if len(ban_state_records) > 0:
            self.state_record_service.batch_update_states(ban_state_records)

        future_list: list[Future] = []

        # 终结技被禁用说明进入了首领封招阶段 这段交互对时间极度敏感 脚本慢 0.1 秒以上就格挡不到
        # 期间角色无法攻击 其他识别都没有意义 继续跑只会占住线程池和 GPU 把下一帧的普攻禁用检测推后
        # 所以只保留普攻可用和两个禁用状态的识别与写回 战斗结束检测在 else 分支 不受这里影响
        if in_battle and ban_result.get(BattleStateEnum.STATUS_ULTIMATE_BAN.value, False):
            if targeted_playcover:
                self._observe_playcover_prompts(screen[:0], screenshot_time, in_battle=True)
            return in_battle

        # 统一提交检测任务
        if in_battle:
            # 闪避相关
            audio_future = _battle_state_check_executor.submit(self.dodge_context.check_dodge_audio, screenshot_time)
            future_list.append(audio_future)
            if self.ctx.model_config.flash_classifier_gpu:
                future_list.append(gpu_executor.submit(self.dodge_context.check_dodge_flash, screen, screenshot_time, audio_future))
            else:
                future_list.append(_battle_state_check_executor.submit(self.dodge_context.check_dodge_flash, screen, screenshot_time, audio_future))

            # 角色状态
            if timing is not None:
                timing.mark('agent_queued_ms')
            if targeted_playcover:
                if detector_token is not None:
                    lease = self.input_admission.acquire(detector_token)
                    if lease is not None:
                        try:
                            future = _battle_state_check_executor.submit(
                                self._check_playcover_for_run, screen, screenshot_time, generation,
                                detector_session, detector_operator, detector_token,
                            )
                        except BaseException:
                            lease.release(failed=True)
                            raise
                        lease.until_done(future)
                        future_list.append(future)
                elif detector_operator is None or not detector_operator.is_running:
                    future_list.append(_battle_state_check_executor.submit(
                        self._check_playcover_agent_and_assist, screen, screenshot_time, generation,
                    ))
            else:
                future_list.append(_battle_state_check_executor.submit(
                    self.agent_context.check_agent_related, screen, screenshot_time,
                ))

            # 目标状态
            future_list.append(_battle_state_check_executor.submit(self.target_context.run_all_checks, screen, screenshot_time))

            # 快速支援
            if not targeted_playcover:
                future_list.append(_battle_state_check_executor.submit(self.check_quick_assist, screen, screenshot_time))
            future_list.append(_battle_state_check_executor.submit(self.check_switch_backup, screen, screenshot_time))

            # 距离
            if check_distance:
                if self.ctx.model_config.ocr_use_gpu:
                    future_list.append(gpu_executor.submit(self._check_distance_with_lock, screen, screenshot_time))
                else:
                    future_list.append(_battle_state_check_executor.submit(self._check_distance_with_lock, screen, screenshot_time))
        else:
            # 连携
            if not targeted_playcover:
                run_context = getattr(self.ctx, 'run_context', None)
                handoff = getattr(run_context, 'input_handoff', None)
                if detector_token is not None:
                    lease = self.input_admission.acquire(detector_token)
                    if lease is not None:
                        def check_chain() -> None:
                            self._check_chain_for_run(
                                screen, screenshot_time, generation, detector_session,
                                detector_operator, detector_token,
                            )

                        try:
                            future = (_battle_state_check_executor.submit(check_chain) if handoff is None
                                      else handoff.submit_worker(_battle_state_check_executor, check_chain))
                        except BaseException:
                            lease.release(failed=True)
                            raise
                        lease.until_done(future)
                        future_list.append(future)
                elif detector_operator is None or not detector_operator.is_running:
                    if handoff is None:
                        future_list.append(_battle_state_check_executor.submit(self.check_chain_attack, screen, screenshot_time))
                    else:
                        future_list.append(handoff.submit_worker(
                            _battle_state_check_executor,
                            lambda: self.check_chain_attack(screen, screenshot_time),
                        ))

            # 战斗结束
            check_battle_end = check_battle_end_normal_result or check_battle_end_hollow_result or check_battle_end_defense_result
            if check_battle_end:
                if self.ctx.model_config.ocr_use_gpu:
                    executor = gpu_executor
                else:
                    executor = _battle_state_check_executor
                future_list.append(executor.submit(
                    self._check_battle_end,
                    screen, screenshot_time,
                    check_battle_end_normal_result, check_battle_end_hollow_result, check_battle_end_defense_result
                ))

        # 统一处理结果
        for future in future_list:
            future.add_done_callback(thread_utils.handle_future_result)

        if sync:
            for future in future_list:
                future.result()

        return in_battle

    def _check_playcover_for_run(
        self, screen: MatLike, screenshot_time: float, generation: int, session: float,
        operator: AutoBattleOperator, token: RunInputToken,
    ) -> None:
        if (self._stopping or generation != self._stop_generation or operator is not self.auto_op
                or session != self.state_record_service.started_at or screenshot_time < session):
            return
        try:
            with bind_run_input(self.input_admission, token):
                self._check_playcover_agent_and_assist(screen, screenshot_time, generation)
        except RunInputRevoked:
            return

    def _check_chain_for_run(
        self, screen: MatLike, screenshot_time: float, generation: int, session: float,
        operator: AutoBattleOperator, token: RunInputToken,
    ) -> None:
        if (self._stopping or generation != self._stop_generation or operator is not self.auto_op
                or session != self.state_record_service.started_at or screenshot_time < session):
            return
        with bind_run_input(self.input_admission, token):
            self.check_chain_attack(screen, screenshot_time)

    def check_chain_attack(self, screen: MatLike, screenshot_time: float) -> None:
        """
        识别连携技
        """
        if not self._check_chain_lock.acquire(blocking=False):
            return

        try:
            if screenshot_time - self._last_check_chain_time < cal_utils.random_in_range(self._check_chain_interval):
                # 还没有达到识别间隔
                return
            self._last_check_chain_time = screenshot_time

            self._check_chain_attack_in_parallel(screen, screenshot_time)
        except RunInputRevoked:
            return
        except Exception:
            log.error(gt('识别连携技出错', model='log'), exc_info=True)
        finally:
            self._check_chain_lock.release()

    def _check_chain_attack_in_parallel(self, screen: MatLike, screenshot_time: float):
        """
        并行识别连携技角色
        """
        c1 = cv2_utils.crop_image_only(screen, self.area_chain_1.rect)
        c2 = cv2_utils.crop_image_only(screen, self.area_chain_2.rect)

        possible_agents = self.agent_context.get_possible_agent_list()

        # 连携技角色识别
        result_agent_list: list[Agent | None] = []
        future_list: list[Future] = []
        future_list.append(_battle_state_check_executor.submit(self._match_chain_agent_in, c1, possible_agents, self.area_chain_1.rect))
        future_list.append(_battle_state_check_executor.submit(self._match_chain_agent_in, c2, possible_agents, self.area_chain_2.rect))

        # 连携条检测（独立运行，结果在方法内部处理）
        _battle_state_check_executor.submit(self._check_chain_bar, screen, screenshot_time)

        for future in future_list:
            try:
                future.add_done_callback(thread_utils.handle_future_result)
                result = future.result()
                result_agent_list.append(result)
            except Exception:
                log.error(gt('识别连携技角色头像失败', model='log'), exc_info=True)
                result_agent_list.append(None)

        state_records: list[StateRecord] = []
        chain_agent_names: set[str] = set()  # 连携技上的角色名称列表
        for i in range(len(result_agent_list)):
            if result_agent_list[i] is None:
                continue
            state_records.append(StateRecord(f'连携技-{i + 1}-{result_agent_list[i].agent_name}', screenshot_time))
            state_records.append(StateRecord(f'连携技-{i + 1}-{result_agent_list[i].agent_type.value}', screenshot_time))
            chain_agent_names.add(result_agent_list[i].agent_name)

        if len(state_records) > 0:
            # 有其中一个能识别时 另一个不能识别的就是邦布
            for i in range(len(result_agent_list)):
                if result_agent_list[i] is not None:
                    continue
                state_records.append(StateRecord(f'连携技-{i + 1}-邦布', screenshot_time))

            state_records.append(StateRecord(BattleStateEnum.STATUS_CHAIN_READY.value, screenshot_time))
            self.state_record_service.batch_update_states(state_records)

            # 检查连携前台角色修正冷却（避免切人过程中重复检测导致误判）
            if screenshot_time - self._last_chain_front_correction_time < 1.0:
                return

            # 记录本次检测时间，无论是否需要切换都进入冷却
            self._last_chain_front_correction_time = screenshot_time

            # 从状态记录系统获取当前前台角色（与UI显示保持一致）
            front_agent_name = None
            for agent_enum in AgentEnum:
                agent_name = agent_enum.value.agent_name
                state_name = f'前台-{agent_name}'
                recorder = self.state_record_service.get_state_recorder(state_name)
                if recorder is not None and recorder.last_record_time > 0:
                    front_agent_name = agent_name
                    break

            # 检查前台角色是否在连携技列表中
            if front_agent_name and front_agent_name in chain_agent_names:
                # 前台角色在连携技列表中，找到第一个不在连携技列表中的后台角色
                team_info = self.agent_context.team_info
                if team_info.agent_list and len(team_info.agent_list) > 0:
                    for i in range(1, len(team_info.agent_list)):
                        back_agent = team_info.agent_list[i].agent
                        if back_agent and back_agent.agent_name not in chain_agent_names:
                            # 切换到这个后台角色
                            log.info(gt('前台角色 {front_agent_name} 在连携技中，切换到 {agent_name}', model='log').format(front_agent_name=front_agent_name, agent_name=back_agent.agent_name))
                            self.switch_by_name(back_agent.agent_name)
                            break

    def _match_chain_agent_in(self, img: MatLike, possible_agents: list[tuple[Agent, str | None]] | None, area_rect: Rect) -> Agent | None:
        """
        在候选列表重匹配角色
        :param img: 裁剪好的连携技头像图片
        :param possible_agents: 候选角色列表
        :param area_rect: 裁剪区域，用于 overlay 识别框坐标偏移
        :return:
        """
        prefix = 'avatar_chain_'
        bus = getattr(self.ctx, 'debug_trace_bus', None)
        if bus is not None:
            bus.set_crop_offset(area_rect.x1, area_rect.y1)
        try:
            for agent, specific_template_id in possible_agents:
                # 上次识别过的模板 ID，接着用
                if specific_template_id:
                    template_to_check = prefix + specific_template_id
                    mrl = self.ctx.tm.match_template(img, 'battle', template_to_check, threshold=0.8)
                    if mrl.max is not None:
                        return agent
                # 没有上次识别过的模板 ID，匹配所有可能的模板 ID
                else:
                    for template_id in agent.template_id_list:
                        template_to_check = prefix + template_id
                        mrl = self.ctx.tm.match_template(img, 'battle', template_to_check, threshold=0.8)
                        if mrl.max is not None:
                            return agent
        finally:
            if bus is not None:
                bus.reset_crop_offset()

        return None

    def _check_chain_bar(self, screen: MatLike, screenshot_time: float, *, publish: bool = True) -> bool:
        """
        检测连携条的轮廓
        :return: 是否检测到轮廓
        """
        try:
            # 运行连携条的CV流水线
            cv_result = self.ctx.cv_service.run_pipeline(
                '战斗-连携条',
                screen,
                debug_mode=False,
                start_time=screenshot_time,
                timeout=1.0
            )

            # 检查是否有轮廓
            if cv_result is not None and cv_result.is_success and len(cv_result.contours) > 0:
                # 更新状态"连携技-准备"
                if publish:
                    self.state_record_service.update_state(
                        StateRecord('连携技-准备', screenshot_time)
                    )
                return True
            else:
                # 没有检测到轮廓，不更新状态
                return False
        except Exception:
            log.error(gt('检测连携条轮廓失败', model='log'), exc_info=True)
            return False

    def check_quick_assist(self, screen: MatLike, screenshot_time: float) -> None:
        """
        识别快速支援
        """
        if not self._check_quick_lock.acquire(blocking=False):
            return

        try:
            if screenshot_time - self._last_check_quick_time < cal_utils.random_in_range(self._check_quick_interval):
                # 还没有达到识别间隔
                return
            self._last_check_quick_time = screenshot_time

            part = cv2_utils.crop_image_only(screen, self.area_btn_switch.rect)

            possible_agents = self.agent_context.get_possible_agent_list()

            agent = self._match_quick_assist_agent_in(part, possible_agents, self.area_btn_switch.rect)

            if agent is not None:
                state_records: list[StateRecord] = [
                    StateRecord(f'快速支援-{agent.agent_name}', screenshot_time),
                    StateRecord(f'快速支援-{agent.agent_type.value}', screenshot_time),
                    StateRecord(BattleStateEnum.STATUS_QUICK_ASSIST_READY.value, screenshot_time),
                ]
                self.state_record_service.batch_update_states(state_records)
        except Exception:
            log.error(gt('识别快速支援失败', model='log'), exc_info=True)
        finally:
            self._check_quick_lock.release()

    def check_switch_backup(self, screen: MatLike, screenshot_time: float) -> None:
        """
        识别切换后援按键是否可用
        """
        if not self._check_switch_backup_lock.acquire(blocking=False):
            return

        try:
            if screenshot_time - self._last_check_switch_backup_time < cal_utils.random_in_range(self._check_switch_backup_interval):
                # 还没有达到识别间隔
                return
            self._last_check_switch_backup_time = screenshot_time

            if self._is_switch_backup_ready(screen):
                self.state_record_service.update_state(
                    StateRecord(BattleStateEnum.STATUS_SWITCH_BACKUP_READY.value, screenshot_time)
                )
        except Exception:
            log.error(gt('识别切换后援失败', model='log'), exc_info=True)
        finally:
            self._check_switch_backup_lock.release()

    def _is_switch_backup_ready(self, screen: MatLike) -> bool:
        """
        通过后援按钮标记与灰度区域的颜色特征，判断当前是否可切换后援。
        """
        mark_part = cv2_utils.crop_image_only(screen, self.area_btn_switch_backup_mark.rect)
        gray_part = cv2_utils.crop_image_only(screen, self.area_btn_switch_backup_gray.rect)

        return self._is_switch_backup_mark_black(mark_part) and self._is_switch_backup_gray_area_colorful(gray_part)

    @staticmethod
    def _is_switch_backup_mark_black(part: MatLike) -> bool:
        """
        判断后援标记内部是否基本全黑。
        """
        if part is None or part.size == 0:
            return False

        hsv = cv2.cvtColor(part, cv2.COLOR_RGB2HSV)
        saturation = hsv[:, :, 1]
        value = hsv[:, :, 2]

        black_mask = (saturation <= 10) & (value <= 20)
        black_ratio = float(np.mean(black_mask))
        return black_ratio >= 0.9

    @staticmethod
    def _is_switch_backup_gray_area_colorful(part: MatLike) -> bool:
        """
        判断后援按钮灰度区域是否已经明显变成彩色。
        """
        if part is None or part.size == 0:
            return False

        hsv = cv2.cvtColor(part, cv2.COLOR_RGB2HSV)
        saturation = hsv[:, :, 1]
        value = hsv[:, :, 2]

        colorful_mask = (saturation >= 40) & (value >= 90)
        gray_mask = (saturation <= 10) & (np.abs(value.astype(np.int16) - 150) <= 20)

        colorful_ratio = float(np.mean(colorful_mask))
        gray_ratio = float(np.mean(gray_mask))

        if colorful_ratio < 0.5:
            return False

        return gray_ratio <= 0.2

    def _match_quick_assist_agent_in(self, img: MatLike, possible_agents: list[tuple[Agent, str | None]] | None, area_rect: Rect) -> Agent | None:
        """
        在候选列表重匹配角色
        :param img: 裁剪好的快速支援头像图片
        :param possible_agents: 候选角色列表
        :param area_rect: 裁剪区域，用于 overlay 识别框坐标偏移
        :return:
        """
        prefix = 'avatar_quick_'
        bus = getattr(self.ctx, 'debug_trace_bus', None)
        if bus is not None:
            bus.set_crop_offset(area_rect.x1, area_rect.y1)
        try:
            for agent, specific_template_id in possible_agents:
                # 上次识别过的模板 ID，接着用
                if specific_template_id:
                    template_to_check = prefix + specific_template_id
                    mrl = self.ctx.tm.match_template(img, 'battle', template_to_check, threshold=0.8)
                    if mrl.max is not None:
                        return agent
                # 没有上次识别过的模板 ID，匹配所有可能的模板 ID
                else:
                    for template_id in agent.template_id_list:
                        template_to_check = prefix + template_id
                        mrl = self.ctx.tm.match_template(img, 'battle', template_to_check, threshold=0.8)
                        if mrl.max is not None:
                            return agent
        finally:
            if bus is not None:
                bus.reset_crop_offset()

        return None

    def _check_battle_end(self, screen: MatLike, screenshot_time: float,
                          check_battle_end_normal_result: bool,
                          check_battle_end_hollow_result: bool,
                          check_battle_end_defense_result: bool = False,) -> None:
        if not self._check_end_lock.acquire(blocking=False):
            return

        try:
            if screenshot_time - self._last_check_end_time < cal_utils.random_in_range(self._check_end_interval):
                # 还没有达到识别间隔
                return
            self._last_check_end_time = screenshot_time

            if check_battle_end_hollow_result:
                result = screen_utils.find_area(ctx=self.ctx, screen=screen,
                                                screen_name='零号空洞-战斗', area_name='挑战结果')
                if result == FindAreaResultEnum.TRUE:
                    self.last_check_end_result = '零号空洞-挑战结果'
                    return

                result = screen_utils.find_area(ctx=self.ctx, screen=screen,
                                                screen_name='零号空洞-事件', area_name='背包')
                if result == FindAreaResultEnum.TRUE:
                    self.last_check_end_result = '零号空洞-背包'
                    return

                result = screen_utils.find_area(ctx=self.ctx, screen=screen,
                                                screen_name='零号空洞-战斗', area_name='鸣徽-确定')
                if result == FindAreaResultEnum.TRUE:
                    self.last_check_end_result = '鸣徽-确定'
                    return

                result = screen_utils.find_area(ctx=self.ctx, screen=screen,
                                                screen_name='零号空洞-战斗', area_name='结算周期上限-确认')
                if result == FindAreaResultEnum.TRUE:
                    self.last_check_end_result = '零号空洞-结算周期上限'
                    return

            if check_battle_end_defense_result:
                result = screen_utils.find_area(ctx=self.ctx, screen=screen,
                                                screen_name='式舆防卫战', area_name='战斗结束-退出')
                if result == FindAreaResultEnum.TRUE:
                    self.last_check_end_result = '战斗结束-退出'
                    return

                result = screen_utils.find_area(ctx=self.ctx, screen=screen,
                                                screen_name='式舆防卫战', area_name='战斗结束-撤退')
                if result == FindAreaResultEnum.TRUE:
                    self.last_check_end_result = '战斗结束-撤退'
                    return

            if check_battle_end_normal_result:
                result = screen_utils.find_area(ctx=self.ctx, screen=screen,
                                                screen_name='战斗画面', area_name='战斗结果-完成')
                if result == FindAreaResultEnum.TRUE:
                    self.last_check_end_result = '普通战斗-完成'
                    return
                result = screen_utils.find_area(ctx=self.ctx, screen=screen,
                                                screen_name='战斗画面', area_name='战斗结果-撤退')
                if result == FindAreaResultEnum.TRUE:
                    self.last_check_end_result = '普通战斗-撤退'
                    return

            self.last_check_end_result = None
        except Exception:
            log.error(gt('识别战斗结束失败', model='log'), exc_info=True)
        finally:
            self._check_end_lock.release()

    def _check_distance_with_lock(self, screen: MatLike, screenshot_time: float) -> None:
        if not self._check_distance_lock.acquire(blocking=False):
            return

        try:
            if screenshot_time - self._last_check_distance_time < cal_utils.random_in_range(self._check_distance_interval):
                # 还没有达到识别间隔
                return

            self._last_check_distance_time = screenshot_time

            self.check_battle_distance(screen)
        except Exception:
            log.error(gt('识别距离失败', model='log'), exc_info=True)
        finally:
            self._check_distance_lock.release()

    def check_battle_distance(self, screen: MatLike, last_distance: float | None = None) -> MatchResult:
        """
        识别画面上显示的距离
        :param screen:
        :param last_distance: 上一次使用的距离 极少数情况会出现多个距离 这个时候转动画面保持向特定的距离转动
        :return:
        """
        area = self._check_distance_area
        ocr_result_list = self.ctx.ocr_service.get_ocr_result_list(
            image=screen,
            rect=area.rect,
        )

        distance: float | None = None
        mr: MatchResult | None = None
        for ocr_result in ocr_result_list:
            ocr_word = ocr_result.data
            last_idx = ocr_word.rfind('m')
            if last_idx == -1:
                continue
            pre_str = ocr_word[:last_idx]
            distance = str_utils.get_positive_float(pre_str, None)
            if distance is None:
                continue

            tmp_mr = MatchResult(
                ocr_result.confidence,
                ocr_result.x,
                ocr_result.y,
                ocr_result.w,
                ocr_result.h,
                data=distance
            )

            # 极少数情况下会出现多个距离
            mid_x = self.ctx.project_config.screen_standard_width // 2
            if mr is None:
                mr = tmp_mr
            elif last_distance is not None:
                # 有上一次记录时 需要继续使用上一次的
                if abs(tmp_mr.data - last_distance) < abs(mr.data - last_distance):
                    mr = tmp_mr
            elif abs(tmp_mr.center.x - mid_x) < abs(mr.center.x - mid_x):
                # 选离中间最近的
                mr = tmp_mr

        if mr is not None:
            self.without_distance_times = 0
            self.with_distance_times += 1
            self.last_check_distance = distance
            self._check_distance_interval = 1  # 识别到距离的话 减少识别间隔
        else:
            self.without_distance_times += 1
            self.with_distance_times = 0
            self.last_check_distance = -1
            self._check_distance_interval = 5

        return mr

    def is_normal_attack_btn_available(self, screen: MatLike) -> bool:
        """
        识别普通攻击按钮是否存在 用了粗略判断是否在战斗画面 2~3ms
        :param screen:
        :return:
        """
        template_id: str = self.area_btn_normal.template_id or 'btn_normal_attack'
        threshold: float = 0.9 if template_id == 'btn_normal_attack' else (self.area_btn_normal.template_match_threshold or 0.6)
        mrl = self.ctx.tm.crop_and_match_template(
            screen, self.area_btn_normal.rect,
            self.area_btn_normal.template_sub_dir or 'battle',
            template_id,
            threshold=threshold,
        )
        return mrl.max is not None

    def check_btn_ban(self, screen: MatLike,
                      ban_check_list: list[tuple[str, ScreenArea, str]]) -> dict[str, bool]:
        """
        识别按键是否处于禁用态 禁用时按钮中心显示灰白 X
        :param screen: 游戏画面
        :param ban_check_list: 需要识别的 (状态名, 按钮区域, 模板ID) 列表
        :return: 状态名 -> 是否禁用
        """
        now = time.time()
        if now - self._last_btn_ban_time < BTN_BAN_CHECK_INTERVAL:
            return self._last_btn_ban_result
        self._last_btn_ban_time = now

        future_list: list[Future] = []
        for _, area, template_id in ban_check_list:
            future_list.append(_battle_state_check_executor.submit(
                self._match_btn_ban_gray, screen, area, template_id,
            ))

        result: dict[str, bool] = {}
        for (state_name, _, _), future in zip(ban_check_list, future_list, strict=True):
            try:
                result[state_name] = future.result()
            except Exception:
                log.error(gt('识别按键禁用状态失败 %(v)s', model='log'), {'v': state_name}, exc_info=True)

        self._last_btn_ban_result = result
        return result

    def _match_btn_ban_gray(self, screen: MatLike, area: ScreenArea, template_id: str) -> bool:
        """
        灰度识别按键禁用图标
        禁用图标是灰白的 X 颜色不提供额外信息 灰度匹配比彩色快四倍 判定结果一致
        :param screen: 游戏画面
        :param area: 按钮区域
        :param template_id: 禁用图标模板ID
        :return: 是否命中禁用图标
        """
        part = cv2_utils.crop_image_only(screen, area.rect)
        part_gray = cv2.cvtColor(part, cv2.COLOR_RGB2GRAY)
        # 裁剪后的小图原点是 (0,0) 匹配前把区域左上角压进偏移 调试覆盖层才能把框画在真实位置
        bus = self.ctx.tm.debug_trace_bus
        if bus is not None:
            parent_x, parent_y = bus.crop_offset
            bus.set_crop_offset(parent_x + area.rect.x1, parent_y + area.rect.y1)
        try:
            mrl = self.ctx.tm.match_template(part_gray, 'battle', template_id,
                                             template_type='gray', threshold=0.9)
        finally:
            if bus is not None:
                bus.reset_crop_offset()
        return mrl.max is not None

    def _update_btn_ban_states(self, ban_result: dict[str, bool], screenshot_time: float) -> list[StateRecord]:
        """
        更新按键禁用状态
        禁用与可用是两套独立信号 可以同时成立
        本次没有识别的状态视为未禁用 会清掉禁用状态 这样禁用解除后能及时复位
        禁用期间只记录首次识别到的时间 不刷新 因此可以用 [状态, 时间下限, 时间上限] 判断已经禁用了多久
        :param ban_result: 状态名 -> 是否禁用
        :param screenshot_time: 截图时间
        :return: 需要投递的状态记录
        """
        state_records: list[StateRecord] = []
        for state_name in [BattleStateEnum.STATUS_NORMAL_ATTACK_BAN.value,
                           # 特殊攻击的禁用图标暂时不检测 要用时取消下面的注释
                           # BattleStateEnum.STATUS_SPECIAL_BAN.value,
                           BattleStateEnum.STATUS_ULTIMATE_BAN.value]:
            if ban_result.get(state_name, False):
                if state_name in self._btn_ban_first_time:
                    continue  # 已经在禁用中 不刷新时间
                self._btn_ban_first_time[state_name] = screenshot_time
                state_records.append(StateRecord(state_name, screenshot_time))
            elif state_name in self._btn_ban_first_time:
                del self._btn_ban_first_time[state_name]
                state_records.append(StateRecord(state_name, is_clear=True))

        return state_records

    def start_context_async(self) -> None:
        """
        启动上下文
        :return:
        """
        self.dodge_context.start_context_async()

    def stop_context(self) -> None:
        """
        暂停上下文
        :return:
        """
        log.info(gt('松开所有按键', model='log'))
        buttons = (
            *self._switch_release_buttons(),
            self.switch_next, self.switch_prev, self.switch_backup, self.lock,
            self.ultimate, self.chain_cancel, self.chain_left, self.chain_right,
        )
        _cleanup(
            self.dodge_context.stop_context,
            *(partial(button, release=True) for button in buttons if button not in self._released_inputs),
        )

    def _switch_release_buttons(self) -> tuple[Callable[..., None], ...]:
        return (
            self.dodge, self.normal_attack, self.special_attack,
            self.move_w, self.move_s, self.move_a, self.move_d,
        )

    def _release_keys(self) -> None:
        """Release buttons that can conflict with a switch."""
        for button in self._switch_release_buttons():
            button(release=True)
