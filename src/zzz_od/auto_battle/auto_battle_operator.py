from __future__ import annotations

import os
import time
from concurrent.futures import Future, ThreadPoolExecutor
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
from one_dragon.utils import thread_utils
from one_dragon.utils.i18_utils import gt
from one_dragon.utils.log_utils import log
from zzz_od.auto_battle.atomic_op.btn_common import AtomicBtnCommon
from zzz_od.auto_battle.atomic_op.btn_lock import AtomicBtnLock
from zzz_od.auto_battle.atomic_op.conditional_step import AtomicConditionalStep
from zzz_od.auto_battle.atomic_op.turn import AtomicTurn
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum
from zzz_od.auto_battle.playcover_prompts import TARGETED_PROMPT_ACTIONS, PromptTiming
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
                trace_playcover(
                    'prompt_rejected', phase='rule_match', reason='no_matching_branch', trigger=state_name,
                    trigger_captured_at=run_stop.record.trigger_time if isinstance(run_stop, _QueuedTrigger) else None,
                    **timing.fields(),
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

    def start_running_async(self, *, started_at: float | None = None) -> bool:
        with self._lifecycle_lock:
            if self.is_running or self._pending_start is not None:
                return False
            if not self._inited:
                return super().start_running_async()
            ready = self._pending_start = Event()
            generation = self._periodic_generation + 1

        # Reserve the periodic worker before the scheduler can accept any input.
        # A stop or a newer start may supersede us during submission.
        started = False

        def run_when_ready() -> None:
            ready.wait()
            if started and generation == self._periodic_generation:
                self.operate_periodically(generation)

        try:
            future = _auto_battle_operator_executor.submit(run_when_ready)
            future.add_done_callback(thread_utils.handle_future_result)
            with self._lifecycle_lock:
                if self._pending_start is not ready:
                    return False
                if self._guard_states:
                    self._guard_started_at = time.time() if started_at is None else started_at
                started = super().start_running_async()
                if started:
                    self._periodic_generation = generation
                    self._stop_event.clear()
                return started
        finally:
            with self._lifecycle_lock:
                if self._pending_start is ready:
                    self._pending_start = None
            ready.set()

    def operate_periodically(self, generation: int) -> None:
        """
        周期性完成动作

        1. 锁定敌人
        2. 转向 - 有机会找到后方太远的敌人；迷失之地可以转动下层入口
        :return:
        """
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
                lock_op.execute()
                self.last_lock_time = now
                any_done = True
            if not self.is_running:
                break
            if self.auto_turn_interval > 0 and now - self.last_turn_time > self.auto_turn_interval:
                turn_op.execute()
                self.last_turn_time = now
                any_done = True

            if not any_done:
                if self._stop_event.wait(timeout=0.2):
                    break

    def _on_normal_scene_idle(self, trigger_time: float) -> None:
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
        self._last_fallback_attack_time = now

        controller = self.ctx.ctx.controller
        if controller is None:
            return
        controller.normal_attack()

    def stop_running(self) -> None:
        """
        停止执行
        """
        with self._lifecycle_lock:
            self._pending_start = None
            self._periodic_generation += 1
            self._stop_event.set()
        super().stop_running()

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
