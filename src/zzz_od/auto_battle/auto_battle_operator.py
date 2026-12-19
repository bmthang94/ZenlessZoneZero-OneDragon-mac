from __future__ import annotations

import os
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import ContextVar
from threading import Event, Lock
from typing import TYPE_CHECKING, Any

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operator import (
    ConditionalOperator,
    _QueuedTrigger,
)
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.operation.run_input_admission import (
    RunInputCleanup,
    RunInputRejected,
    RunInputRevoked,
    RunInputToken,
    bind_run_cleanup,
    bind_run_input,
)
from one_dragon.utils import thread_utils
from one_dragon.utils.i18_utils import gt
from one_dragon.utils.log_utils import log
from zzz_od.auto_battle.atomic_op.btn_common import AtomicBtnCommon
from zzz_od.auto_battle.atomic_op.btn_lock import AtomicBtnLock
from zzz_od.auto_battle.atomic_op.conditional_step import AtomicConditionalStep
from zzz_od.auto_battle.atomic_op.turn import AtomicTurn
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum
from zzz_od.auto_battle.playcover_prompts import (
    PROMPT_MAX_AGE,
    TARGETED_PROMPT_ACTIONS,
    PromptAction,
    PromptTiming,
)
from zzz_od.context.zzz_context import ZContext
from zzz_od.controller.button_dispatch import playcover_trace_enabled, trace_playcover

if TYPE_CHECKING:
    from one_dragon.base.conditional_operation.execution_info import ExecutionInfo
    from one_dragon.base.conditional_operation.scene import Scene
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
    from zzz_od.auto_battle.playcover_prompts import ChainRecoveryTrace

_auto_battle_operator_executor = ThreadPoolExecutor(thread_name_prefix='_auto_battle_operator_executor', max_workers=2)

# 自动战斗配置的默认回退模板名
FALLBACK_TEMPLATE_NAME = '全配队通用'
# 战斗中未匹配到执行信息时的兜底普攻间隔(秒)
FALLBACK_ATTACK_INTERVAL = 0.2
_VELINA_MISS_TRACE_INTERVAL: float = 1.0
_PROMPT_MISS_TRACE_INTERVAL: float = 1.0
_PROMPT_TRIGGERS = frozenset((
    BattleStateEnum.STATUS_CHAIN_READY.value, BattleStateEnum.STATUS_QUICK_ASSIST_READY.value,
))
_REMIELLE_RECOVERY_BRANCHES = frozenset((
    'Request Phoenix', 'Retry one interrupted Shift after Chain', 'Retry one missed Phoenix handoff from fresh Remielle',
    'Recover one Phoenix handoff after missed Chain',
))
_prompt_rule_miss: ContextVar[list[PromptTiming] | None] = ContextVar('prompt_rule_miss', default=None)

# Keep these literals aligned with YoloStateEventEnum without importing its audio runtime.
_DODGE_TRIGGERS = frozenset(('闪避识别-黄光', '闪避识别-红光'))
_DODGE_MISS_TRACE_INTERVAL: float = 1.0
_dodge_rule_miss: ContextVar[list[tuple[Scene, float]] | None] = ContextVar('dodge_rule_miss', default=None)
_dodge_trigger_record: ContextVar[StateRecord | None] = ContextVar('dodge_trigger_record', default=None)


class AutoBattleOperator(ConditionalOperator):

    def __init__(
        self,
        ctx: AutoBattleContext,
        sub_dir: str,
        template_name: str,
        read_from_merged: bool = True,
    ):
        original_file_path = ConditionalOperatorLoader.get_yaml_file_path(
            sub_dir=[sub_dir],
            template_name=template_name,
            read_from_merged=read_from_merged,
        )
        if not os.path.exists(original_file_path):
            log.warning(gt('自动战斗配置 {original_file_path} 不存在，回退到 {FALLBACK_TEMPLATE_NAME}', model='log').format(original_file_path=original_file_path, FALLBACK_TEMPLATE_NAME=FALLBACK_TEMPLATE_NAME))
            template_name = FALLBACK_TEMPLATE_NAME

        ConditionalOperator.__init__(
            self,
            sub_dir=[sub_dir],
            template_name=template_name,
            operation_template_sub_dir=['auto_battle_operation'],
            state_handler_template_sub_dir=['auto_battle_state_handler'],
            read_from_merged=read_from_merged,
            state_record_service=ctx.state_record_service,
        )

        # 配置文件的zzz定制内容
        self.author: str = ''  #  作者
        self.homepage: str = ''
        self.thanks: str = ''
        self.version: str = ''
        self.introduction: str = ''
        self.team_list: list[list[str]] = []  # 配队信息

        self.check_dodge_interval: float = 0.02  # 检测闪避的间隔
        self.check_agent_interval: float = 0.5  # 检测代理人的间隔
        self.check_chain_interval: float = 1  # 检测连携技的间隔
        self.check_quick_interval: float = 0.5  # 检测快速支援的间隔
        self.check_end_interval: float = 5  # 检测战斗结束的间隔
        self.target_lock_interval: float = 1  # 检测锁定目标的间隔
        self.abnormal_status_interval: float = 0  # 检测异常状态的间隔
        self.auto_lock_interval = 1  # 自动锁定的间隔
        self.auto_turn_interval = 2  # 自动转向的间隔

        self.ctx: AutoBattleContext = ctx
        self._last_prompt_miss_trace: dict[str, float] = {}
        self._last_dodge_miss_trace: dict[str, float] = {}
        self._velina_match_trace: tuple[ExecutionInfo, dict[str, object]] | None = None

        # 自动周期
        self.last_lock_time: float = 0  # 上一次锁定的时间
        self.last_turn_time: float = 0  # 上一次转动视角的时间
        self._last_fallback_attack_time: float = 0  # 上一次兜底普攻的时间
        self.fallback_attack_enabled: bool = True  # 是否启用兜底普攻
        self._next_velina_miss_trace: float = 0.0
        self.has_targeted_prompts: bool = False

        # 停止事件
        self._lifecycle_lock = Lock()
        self._pending_start: Event | None = None
        self._stop_event = Event()
        self._periodic_generation: int = 0  # 会话代际计数器
        self._input_admission = ctx.input_admission
        self._periodic_tokens: dict[int, RunInputToken] = {}
        self._guard_states: set[str] = set()
        self._guard_started_at: float = 0.0

    def load_other_info(self, data: dict[str, Any]) -> None:
        """
        加载其他所需的信息

        Args:
            data: 配置文件内容
        """
        self.has_targeted_prompts = False
        self.author = data.get('author', '')
        self.homepage = data.get('homepage', 'https://qm.qq.com/q/wuVRYuZzkA')
        self.thanks = data.get('thanks', '')
        self.version = data.get('version', '')
        self.introduction = data.get('introduction', '')
        self.team_list = data.get('team_list', [])

        self.check_dodge_interval = data.get('check_dodge_interval', 0.02)
        self.check_agent_interval = data.get('check_agent_interval', 0.5)
        self.check_chain_interval = data.get('check_chain_interval', 1)
        self.check_quick_interval = data.get('check_quick_interval', 0.5)
        self.check_end_interval = data.get('check_end_interval', 5)
        self.target_lock_interval = data.get('target_lock_interval', 1)
        self.abnormal_status_interval = data.get('abnormal_status_interval', 0)
        self.auto_lock_interval = data.get('auto_lock_interval', 1)
        self.auto_turn_interval = data.get('auto_turn_interval', 2)
        self.fallback_attack_enabled = data.get('fallback_attack_enabled', True)

    def init_before_running(self) -> tuple[bool, str]:
        """
        运行前进行初始化
        :return:
        """
        try:
            ConditionalOperator.init(self)
            log.info(gt('自动战斗配置加载成功 {get_template_name}', model='log').format(get_template_name=self.get_template_name()))
            return True, ''
        except Exception:
            log.error(gt('自动战斗初始化失败 如果是共享配队文件请在群内提醒对应作者修复', model='log'), exc_info=True)
            return False, '初始化失败'

    def load_template_for_operation(
        self, operation: OperationDef, usage_operation_templates: set[str]
    ) -> list[OperationDef]:
        # The native loader would replace the entire guard before factory validation.
        if operation.op_name == 'conditional_step' and operation.operation_template is not None:
            raise ValueError('Remove operation_template from the guarded step.')
        return super().load_template_for_operation(operation, usage_operation_templates)

    def build(self) -> None:
        self._guard_states.clear()
        super().build()
        if self._guard_states:
            self.usage_states.update(self._guard_states)

    def _start_task(
        self, info: ExecutionInfo, scene_id: int, trigger_time: float,
    ) -> Future[bool]:
        if info.trigger in _DODGE_TRIGGERS:
            cue_record = _dodge_trigger_record.get()
            cue_recorded_at = (
                cue_record.trigger_time
                if cue_record is not None and cue_record.state_name == info.trigger else None
            )
            if cue_recorded_at is None:
                recorder = self.state_record_service.get_state_recorder(info.trigger)
                if recorder is not None and recorder.last_record_time > 0:
                    cue_recorded_at = recorder.last_record_time
            for operation in info.op_list:
                if isinstance(operation, AtomicBtnCommon) and operation.op_name == BattleStateEnum.BTN_DODGE.value:
                    operation.trace_cue_name = info.trigger
                    operation.trace_cue_recorded_at = cue_recorded_at
        match_trace, self._velina_match_trace = self._velina_match_trace, None
        if playcover_trace_enabled() and getattr(self.ctx.ctx, 'is_playcover_touch_ui', False) is True:
            observation = match_trace[1] if match_trace is not None and match_trace[0] is info else None
            trace_playcover(
                'rule_matched', matched_at=trigger_time, trigger=info.trigger or 'routine',
                rule=info.expr_display[:360],
                operations=tuple(op.op_name[:80] for op in info.op_list[:12]),
                match_observation=observation,
                display_hud=self.ctx.agent_context.trace_hud_fields(time.time()),
            )
        return super()._start_task(info, scene_id, trigger_time)

    def _match_scene(self, scene: Scene, now: float) -> tuple[ExecutionInfo | None, bool]:
        self._velina_match_trace = None
        recovery = None
        recovery_frame = None
        if (scene is self.normal_scene and self.has_targeted_prompts
                and getattr(self.ctx.ctx, 'is_playcover_touch_ui', False)):
            in_battle = self.ctx.last_check_in_battle
            blocked = 'outside_battle' if not in_battle else 'prompt_confirmation_pending' if (
                self.ctx.playcover_prompt_pending(now)
            ) else None
            if playcover_trace_enabled():
                recovery = self.ctx._playcover_prompts.chain_recovery_trace
            if blocked is not None:
                if recovery is not None:
                    self._trace_remielle_recovery_miss(scene, now, recovery, blocked)
                return None, False
            recovery_frame = self.ctx._playcover_prompts.missed_chain_hud_at
        trace_routine = (
            scene is self.normal_scene and playcover_trace_enabled()
            and getattr(self.ctx.ctx, 'is_playcover_touch_ui', False) is True
        )
        trace_due = trace_routine and now >= self._next_velina_miss_trace
        trace_velina_match = trace_routine and '前台-维琳娜' in scene.usage_states
        recovery_due = recovery is not None and (recovery.hud_returned, 'no_match') not in recovery.misses
        version = (
            self.state_record_service.observation_version(scene.usage_states)
            if trace_due or trace_velina_match or recovery_due else None
        )
        info, stable_miss = super()._match_scene(scene, now)
        dodge_misses = _dodge_rule_miss.get()
        if dodge_misses is not None and info is None and stable_miss:
            dodge_misses.append((scene, now))
        if info is not None and trace_velina_match and 'Velina' in info.state_list:
            observation = self.ctx.state_record_service.trace_velina_observation(version, now)
            self._velina_match_trace = (info, observation)
        if info is not None and recovery_frame is not None:
            info.op_list = [
                op.for_recovery_frame(recovery_frame) if isinstance(op, AtomicBtnCommon) and op.after_chain_tap else op
                for op in info.op_list
            ]
        prompt_miss = _prompt_rule_miss.get()
        if prompt_miss is not None and stable_miss:
            prompt_miss.append(self.ctx.playcover_prompt_observation_timing(now))
        if info is None and trace_due:
            self._next_velina_miss_trace = now + _VELINA_MISS_TRACE_INTERVAL
            self._trace_velina_miss(scene, now, stable_miss, version)
        if info is None and recovery_due:
            reason = 'no_match' if stable_miss and version is not None else 'observation_pending'
            self._trace_remielle_recovery_miss(scene, now, recovery, reason, version)
        return info, stable_miss

    def _trace_remielle_recovery_miss(
        self, scene: Scene, now: float, recovery: ChainRecoveryTrace, reason: str, version: int | None = None,
    ) -> None:
        key = (recovery.hud_returned, reason)
        if key in recovery.misses:
            return
        hud = self.ctx.agent_context.trace_hud_fields(now)
        if hud.get('front') != 'remielle':
            return
        parent = next((handler for handler in scene.handlers if handler.display_name == 'Remielle'), None)
        if parent is None or parent.state_cal_tree is None:
            return
        trees = {handler.display_name: handler.state_cal_tree for handler in parent.sub_handlers
                 if handler.display_name in _REMIELLE_RECOVERY_BRANCHES and handler.state_cal_tree is not None}
        if 'Request Phoenix' not in trees:
            return
        trees['Remielle'] = parent.state_cal_tree
        states = {}
        conditions = None
        if reason == 'no_match':
            conditions = {name: tree.in_time_range(now) for name, tree in trees.items()}
            for tree in trees.values():
                for recorder in tree.usage_recorders:
                    stamp = recorder.last_record_time
                    states[recorder.state_name] = (recorder.last_value, round((now - stamp) * 1000) if stamp > 0 else None)
            if version != self.state_record_service.observation_version(scene.usage_states):
                reason, states, conditions = 'observation_pending', {}, None
                key = (recovery.hud_returned, reason)
                if key in recovery.misses:
                    return
        recovery.misses.add(key)
        team = self.ctx.agent_context.team_info
        trace_playcover(
            'remielle_recovery_miss', reason=reason, in_battle=self.ctx.last_check_in_battle,
            hud_returned=recovery.hud_returned, conditions=conditions, states_value_age_ms=states,
            **PromptTiming(now, recovery.last_offer_at, (team.observed_at, team.last_touch_at)).fields(), **hud,
        )

    def _trigger_scene(self, state_name: str, run_stop: Event | _QueuedTrigger | None = None) -> None:
        trace_dodge = (
            state_name in _DODGE_TRIGGERS and playcover_trace_enabled()
            and getattr(self.ctx.ctx, 'is_playcover_touch_ui', False) is True
        )
        cue_record = (
            run_stop.record
            if trace_dodge and isinstance(run_stop, _QueuedTrigger) else None
        )
        dodge_misses: list[tuple[Scene, float]] | None = [] if trace_dodge else None
        record_token = _dodge_trigger_record.set(cue_record)
        miss_token = _dodge_rule_miss.set(dodge_misses)
        try:
            self._trigger_scene_with_prompt_trace(state_name, run_stop)
        finally:
            _dodge_rule_miss.reset(miss_token)
            _dodge_trigger_record.reset(record_token)
        if dodge_misses:
            scene, checked_at = dodge_misses[0]
            self._trace_dodge_rejected(scene, checked_at, state_name, cue_record)

    def _trigger_scene_with_prompt_trace(
        self, state_name: str, run_stop: Event | _QueuedTrigger | None = None,
    ) -> None:
        if (state_name not in _PROMPT_TRIGGERS or not self.has_targeted_prompts
                or not getattr(self.ctx.ctx, 'is_playcover_touch_ui', False) or not playcover_trace_enabled()):
            super()._trigger_scene(state_name, run_stop)
            return

        misses: list[PromptTiming] = []
        token = _prompt_rule_miss.set(misses)
        try:
            super()._trigger_scene(state_name, run_stop)
        finally:
            _prompt_rule_miss.reset(token)
        # The base trigger holds the task lock while checking the rule.
        if misses:
            timing = misses[0]
            if timing.checked_at - self._last_prompt_miss_trace.get(state_name, 0) >= _PROMPT_MISS_TRACE_INTERVAL:
                self._last_prompt_miss_trace[state_name] = timing.checked_at
                chain_evidence = (
                    self._chain_miss_evidence(timing, run_stop.record if isinstance(run_stop, _QueuedTrigger) else None)
                    if state_name == BattleStateEnum.STATUS_CHAIN_READY.value else {}
                )
                trace_playcover(
                    'prompt_rejected', phase='rule_match', reason='no_matching_branch', trigger=state_name,
                    trigger_captured_at=run_stop.record.trigger_time if isinstance(run_stop, _QueuedTrigger) else None,
                    **timing.fields(), **chain_evidence,
                )

    def _chain_miss_evidence(self, timing: PromptTiming, trigger: StateRecord | None) -> dict[str, str]:
        """Report limited timing facts only when the queued observation still agrees."""
        result = {'chain_offer_status': 'uncertain', 'chain_team_time_status': 'uncertain',
                  'chain_card_age_status': 'uncertain'}
        tracker = self.ctx._playcover_prompts
        if trigger is None or not tracker.lock.acquire(blocking=False):
            return result
        try:
            sample = tracker.sample
            if sample is None:
                result['chain_offer_status'] = 'missing'
                return result
            if sample.captured_at != trigger.trigger_time or timing.offer_captured_at != sample.captured_at:
                return result
            age = timing.checked_at - sample.captured_at
            result['chain_card_age_status'] = 'fresh' if 0 <= age <= 0.45 else 'expired_or_future'
            if not sample.targets or not any(action != PromptAction.ASSIST for action, _ in sample.targets):
                result['chain_offer_status'] = 'missing'
            elif not 0 <= age <= PROMPT_MAX_AGE:
                result['chain_offer_status'] = 'expired_or_future'
            elif (not sample.dispatchable or sample.viewport is None or tracker.consumed or tracker.pending is not None
                  or sample.session != self.state_record_service.started_at or sample.captured_at < sample.session):
                result['chain_offer_status'] = 'unavailable'
            else:
                result['chain_offer_status'] = 'present_fresh'
            team = self.ctx.agent_context.team_info
            if not team.update_agent_lock.acquire(blocking=False):
                return result
            try:
                if (sample.team_observation is None or timing.team_observation != sample.team_observation
                        or sample.team_observation != (team.observed_at, team.last_touch_at)):
                    return result
                observed, touched = sample.team_observation
                if observed <= 0:
                    result['chain_team_time_status'] = 'missing'
                elif observed <= touched:
                    result['chain_team_time_status'] = 'not_after_touch'
                elif not 0 <= timing.checked_at - observed <= 0.8:
                    result['chain_team_time_status'] = 'stale_or_future'
                else:
                    result['chain_team_time_status'] = 'fresh_after_touch'
            finally:
                team.update_agent_lock.release()
        finally:
            tracker.lock.release()
        return result

    def _trace_dodge_rejected(
        self, scene: Scene, checked_at: float, state_name: str, cue_record: StateRecord | None,
    ) -> None:
        if checked_at - self._last_dodge_miss_trace.get(state_name, 0) < _DODGE_MISS_TRACE_INTERVAL:
            return
        handler = next(
            (entry for entry in scene.handlers if entry.display_name == 'Dodge attack flash outside holds'), None,
        )
        if handler is None:
            return
        self._last_dodge_miss_trace[state_name] = checked_at
        service = self.state_record_service

        def activity(name: str, max_age: float) -> tuple[bool, int | None]:
            recorder = service.get_state_recorder(name)
            recorded_at = recorder.last_record_time if recorder is not None else 0
            if recorded_at <= 0:
                return False, None
            age = checked_at - recorded_at
            return 0 <= age <= max_age, round(age * 1000)

        terms = (
            ('hold_marker_active', '自定义-Hold in progress', 3),
            ('fan_window_active', '自定义-Fan input returned', 3),
            ('phoenix_requested_active', '自定义-Phoenix requested', 1.5),
            ('velina_requested_active', '自定义-Velina requested', 1.5),
            ('remielle_requested_active', '自定义-Remielle requested', 1.5),
            ('chain_prompt_active', BattleStateEnum.STATUS_CHAIN_READY.value, 0.45),
            ('assist_prompt_active', BattleStateEnum.STATUS_QUICK_ASSIST_READY.value, 0.45),
        )
        guards: dict[str, bool] = {}
        ages: dict[str, int | None] = {}
        for label, name, max_age in terms:
            guards[label], ages[name] = activity(name, max_age)

        cue_recorded_at = (
            cue_record.trigger_time
            if cue_record is not None and cue_record.state_name == state_name else None
        )
        if cue_recorded_at is None:
            recorder = service.get_state_recorder(state_name)
            if recorder is not None and recorder.last_record_time > 0:
                cue_recorded_at = recorder.last_record_time
        cue_age = None if cue_recorded_at is None else checked_at - cue_recorded_at
        guards['cue_age_ok'] = cue_age is not None and 0 <= cue_age <= 0.3
        trace_playcover(
            'dodge_rejected', checked_at=checked_at, trigger=state_name,
            cue_recorded_at=cue_recorded_at,
            cue_age_ms=None if cue_age is None else round(cue_age * 1000),
            guards=guards, states_age_ms=ages,
        )

    def _trace_velina_miss(
        self, scene: Scene, now: float, stable_miss: bool, version: int | None,
    ) -> None:
        hud = self.ctx.agent_context.trace_hud_fields(now)
        if hud.get('front') not in (None, 'velina'):
            return
        parent = next((handler for handler in scene.handlers if handler.display_name == 'Velina'), None)
        if parent is None or parent.state_cal_tree is None:
            return
        branches = {
            handler.display_name: handler.state_cal_tree
            for handler in parent.sub_handlers if handler.state_cal_tree is not None
        }
        if 'Build second Windbloom stage' not in branches:
            return

        service = self.ctx.state_record_service
        if not stable_miss or version is None:
            trace_playcover('velina_rule_miss', checked_at=now, outcome='observation_pending', **hud)
            return

        trees = {'Velina': parent.state_cal_tree, **branches}
        conditions = {name: tree.in_time_range(now) for name, tree in trees.items()}
        states = {}
        for tree in trees.values():
            for recorder in tree.usage_recorders:
                recorded_at = recorder.last_record_time
                age_ms = round((now - recorded_at) * 1000) if recorded_at > 0 else None
                states[recorder.state_name] = (recorder.last_value, age_ms)
        ready = service.latest_trace_record('维琳娜-特殊技可用')
        if version != service.observation_version(scene.usage_states):
            trace_playcover('velina_rule_miss', checked_at=now, outcome='observation_changed', **hud)
            return
        trace_playcover(
            'velina_rule_miss', checked_at=now, outcome='no_match',
            conditions=conditions, states_value_age_ms=states,
            special_accepted=None if ready is None else not ready.is_clear,
            special_accepted_age_ms=None if ready is None else round((now - ready.trigger_time) * 1000),
            **hud,
        )

    def get_atomic_op(self, op_def: OperationDef) -> AtomicOp:
        """
        获取一个原子操作

        Args:
            op_def: 操作定义

        Returns:
            AtomicOp: 原子操作
        """
        if op_def.op_name in TARGETED_PROMPT_ACTIONS and 'prompt_agent' in op_def.original_data:
            self.has_targeted_prompts = True
        if op_def.op_name == 'conditional_step':
            team = (
                self.team_list[0]
                if isinstance(self.team_list, list) and len(self.team_list) == 1
                else ()
            )
            step = self.ctx.atomic_op_factory.get_atomic_op(
                op_def, team_names=team, started_at=lambda: self._guard_since(state),
            )
            if isinstance(step, AtomicConditionalStep):
                state = step.spec.state
                self._guard_states.add(state)
            return step
        return self.ctx.atomic_op_factory.get_atomic_op(op_def)

    def dispose(self) -> None:
        """
        销毁 注意要解绑各种事件监听
        :return:
        """
        ConditionalOperator.dispose(self)

    def _guard_since(self, state: str) -> float:
        if state in (BattleStateEnum.STATUS_SPECIAL_READY.value, BattleStateEnum.STATUS_ULTIMATE_READY.value):
            executor = self.running_executor
            since = self.ctx.agent_context.readiness_since(executor.trigger_time if executor else 0)
            return max(self._guard_started_at, since)
        return self._guard_started_at

    def start_running_async(self, *, started_at: float | None = None,
                            managed_token: RunInputToken | None = None) -> bool:
        with self._lifecycle_lock:
            if self.is_running or self._pending_start is not None:
                return False
            if not self._inited:
                if managed_token is not None:
                    return False
                return super().start_running_async()
            token = managed_token if managed_token is not None else self._input_admission.start()
            if token is None:
                return False
            if managed_token is not None and not self._input_admission.is_open(token):
                return False
            if managed_token is not None:
                self._stop_event = Event()
                request = getattr(self, '_managed_start_request', None)
                if request is not None and request.stopped.is_set():
                    self._stop_event.set()
            self._input_token = token
            ready = self._pending_start = Event()
            generation = self._periodic_generation + 1
            self._periodic_tokens[generation] = token

        # Reserve the periodic worker before the scheduler can accept any input.
        # A stop or a newer start may supersede us during submission.
        started = False
        lifetime = self._input_admission.acquire_lifetime(token) if managed_token is not None else None
        if managed_token is not None and lifetime is None:
            with self._lifecycle_lock:
                if self._pending_start is ready:
                    self._pending_start = None
                self._periodic_tokens.pop(generation, None)
            ready.set()
            return False

        def run_when_ready() -> None:
            try:
                ready.wait()
                if started and generation == self._periodic_generation:
                    self.operate_periodically(generation)
            finally:
                with self._lifecycle_lock:
                    self._periodic_tokens.pop(generation, None)

        try:
            run_context = getattr(self.ctx.ctx, 'run_context', None)
            handoff = getattr(run_context, 'input_handoff', None)
            if managed_token is not None:
                expected_handoff = getattr(self, '_managed_handoff', None)
                if handoff is not expected_handoff:
                    raise RuntimeError('The managed input handoff was replaced')
                handoff = expected_handoff
            future = (_auto_battle_operator_executor.submit(run_when_ready) if handoff is None
                      else handoff.submit_worker(_auto_battle_operator_executor, run_when_ready))
            if lifetime is not None:
                lifetime.until_done(future)
            future.add_done_callback(thread_utils.handle_future_result)
            with self._lifecycle_lock:
                if self._pending_start is not ready:
                    return False
                request = getattr(self, '_managed_start_request', None) if managed_token is not None else None
                if request is not None:
                    request.check_final_start()
                    if not self._input_admission.is_open(token):
                        return False
                if self._guard_states:
                    self._guard_started_at = time.time() if started_at is None else started_at
                started = super().start_running_async()
                if started:
                    self._periodic_generation = generation
                    if managed_token is None:
                        self._stop_event.clear()
                return started
        finally:
            if lifetime is not None and not lifetime._bound:
                lifetime.release(failed=True)
            with self._lifecycle_lock:
                if self._pending_start is ready:
                    self._pending_start = None
            if not started:
                cleanup = self._input_admission.close(token)
                if cleanup is not None:
                    cleanup.finish()
            ready.set()

    def operate_periodically(self, generation: int) -> None:
        """
        周期性完成动作

        1. 锁定敌人
        2. 转向 - 有机会找到后方太远的敌人；迷失之地可以转动下层入口
        :return:
        """
        with self._lifecycle_lock:
            input_token = self._periodic_tokens.get(generation)
        if input_token is None:
            return
        if self.auto_lock_interval <= 0 and self.auto_turn_interval <= 0:  # 不开启自动锁定 和 自动转向
            return
        lock_op = AtomicBtnLock(self.ctx)
        turn_op = AtomicTurn(self.ctx, 100)
        while self.is_running and self._periodic_generation == generation:
            now = time.time()

            if not self.ctx.last_check_in_battle:  # 当前画面不是战斗画面 就不运行了
                if self._stop_event.wait(timeout=0.2):
                    break
                continue

            any_done: bool = False
            if not self.is_running:
                break
            if self.auto_lock_interval > 0 and now - self.last_lock_time > self.auto_lock_interval:
                lease = self._input_admission.acquire(input_token)
                if lease is None:
                    if self._input_admission.is_paused(input_token):
                        if self._stop_event.wait(timeout=0.2):
                            break
                        continue
                    return
                try:
                    with bind_run_input(self._input_admission, input_token):
                        lock_op.execute()
                except RunInputRevoked:
                    lease.release()
                    if self._input_admission.is_paused(input_token):
                        if self._stop_event.wait(timeout=0.2):
                            break
                        continue
                    return
                except BaseException:
                    lease.release(failed=True)
                    raise
                else:
                    self.last_lock_time = now
                    lease.release()
                any_done = True
            if not self.is_running:
                break
            if self.auto_turn_interval > 0 and now - self.last_turn_time > self.auto_turn_interval:
                lease = self._input_admission.acquire(input_token)
                if lease is None:
                    if self._input_admission.is_paused(input_token):
                        if self._stop_event.wait(timeout=0.2):
                            break
                        continue
                    return
                try:
                    with bind_run_input(self._input_admission, input_token):
                        turn_op.execute()
                except RunInputRevoked:
                    lease.release()
                    if self._input_admission.is_paused(input_token):
                        if self._stop_event.wait(timeout=0.2):
                            break
                        continue
                    return
                except BaseException:
                    lease.release(failed=True)
                    raise
                else:
                    self.last_turn_time = now
                    lease.release()
                any_done = True

            if not any_done:
                if self._stop_event.wait(timeout=0.2):
                    break

    def _on_normal_scene_idle(self, trigger_time: float, input_token: RunInputToken | None = None) -> None:
        """战斗中未匹配到执行信息时兜底普攻，避免角色站立不动。"""
        if not self.is_running or self.running_executor_cnt.get() > 0:
            return
        if not self.fallback_attack_enabled:
            return
        if not self.ctx.last_check_in_battle:
            return

        now = time.time()
        if now - self._last_fallback_attack_time < FALLBACK_ATTACK_INTERVAL:
            return
        controller = self.ctx.ctx.controller
        if controller is None:
            return
        if input_token is None:
            return
        lease = self._input_admission.acquire(input_token)
        if lease is None:
            return
        try:
            self._last_fallback_attack_time = now
            with bind_run_input(self._input_admission, input_token):
                controller.normal_attack()
        except RunInputRevoked:
            lease.release()
            return
        except BaseException:
            lease.release(failed=True)
            raise
        else:
            lease.release()

    def _end_run(self) -> None:
        super()._end_run()
        token = self._input_token
        if token is not None:
            cleanup = self._input_admission.close(token)
            if cleanup is not None:
                cleanup.finish(failed=True)

    def stop_running(self) -> None:
        """
        停止执行
        """
        token = getattr(self, '_managed_stop_token', None)
        if token is not None:
            self.ctx._stop_managed_operator(self, token)
            return
        self._stop_running_with_context(None)

    def _stop_managed_owned(self, cleanup: RunInputCleanup) -> Future[None] | None:
        if cleanup._owner is not self._input_admission or cleanup._token is not self._input_token:
            raise RunInputRejected('The cleanup does not belong to this input run')
        with self._lifecycle_lock:
            self._pending_start = None
            self._periodic_generation += 1
            self._stop_event.set()
        return super().stop_running_managed()

    def stop_running_with_context(self, context_cleanup: Callable[[], None]) -> None:
        self._stop_running_with_context(context_cleanup)

    def _stop_running_with_context(self, context_cleanup: Callable[[], None] | None) -> None:
        from zzz_od.auto_battle.auto_battle_context import _cleanup

        with self._lifecycle_lock:
            token = self._input_token
            cleanup = self._input_admission.close(token) if token is not None else None
            self._pending_start = None
            self._periodic_generation += 1
            self._stop_event.set()
        if token is not None and cleanup is None:
            if context_cleanup is not None:
                context_cleanup()
            return
        try:
            with bind_run_cleanup(cleanup) if cleanup is not None else nullcontext():
                if context_cleanup is None:
                    super().stop_running()
                else:
                    _cleanup(super().stop_running, context_cleanup)
        except BaseException:
            if cleanup is not None:
                cleanup.finish(failed=True)
            raise
        else:
            if cleanup is not None:
                cleanup.finish()

    @staticmethod
    def after_app_shutdown() -> None:
        """
        整个脚本运行结束后的清理
        """
        _auto_battle_operator_executor.shutdown(wait=False, cancel_futures=True)


def __debug():
    ctx = ZContext()
    ctx.init()
    auto_op = AutoBattleOperator(ctx.auto_battle_context, 'auto_battle', '全配队通用')
    auto_op.init()
    print(auto_op.usage_states)
    # auto_op.start_running_async()
    # time.sleep(5)
    # auto_op.stop_running()


if __name__ == '__main__':
    __debug()
